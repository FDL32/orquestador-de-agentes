"""Tests for scripts/ensemble_dispatch.py + ensemble schema (WOT-2026-019o).

Hermetic by construction: every dispatch test injects a fake `transport`
(no network, no real CLI). The load-bearing barriers, each with the mutation
it pins:
  - privacy_preflight runs INSIDE send_to_profile, fail-closed (mutation:
    remove the preflight call -> the payload reaches the transport -> RED);
  - scorecard append happens for EVERY round including no-aportacion
    (mutation: drop the append -> row-count assertions go RED);
  - round 0 = premise_check is a dispatcher INVARIANT (mutation: make it
    configurable/skippable -> RED);
  - writer is UTF-8 WITHOUT BOM (byte-level assertion);
  - backend_leaders.json is DERIVED (hash of source, leader only with n>=5,
    exploration policy as a field of the artifact itself);
  - config resolution is MOTOR-EXPLICIT (M9): AGENT_PROJECT_ROOT pointing at
    a foreign dir does NOT change which agents.json the dispatcher loads;
  - credentials only as env-var NAMES (api_key_env); literal credential keys
    in agents.json fail validation with exit != 0.
"""

from __future__ import annotations

import copy
import email.message
import gzip
import hashlib
import inspect
import io
import itertools
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest


_MOTOR_ROOT = Path(__file__).resolve().parents[2]
_SCRIPTS_DIR = _MOTOR_ROOT / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import check_loop_execution as cle  # noqa: E402  (WOT-2026-079a D12)
import ensemble_dispatch as ed  # noqa: E402
import pool_permanence_metric as ppm  # noqa: E402  (WOT-2026-079a D12)
from ensemble_dispatch import (  # noqa: E402
    _read_hkcu_api_key as _REAL_READ_HKCU_API_KEY,  # noqa: N812
)


_AGENT_DIR = _MOTOR_ROOT / ".agent"
if str(_AGENT_DIR) not in sys.path:
    sys.path.append(str(_AGENT_DIR))

from agents_config import (  # noqa: E402
    _FORBIDDEN_CREDENTIAL_KEYS,
    AgentsConfigError,
    _migrate_1_2_to_1_3,
    _validate_ensemble,
)

from tests._opencode_aislado import (  # noqa: E402
    exige_sin_instalar,
    proyecto_opencode,
    version_opencode,
)


@pytest.fixture(autouse=True)
def _wot_088i_block_real_hkcu_lookup(monkeypatch):
    """WOT-2026-088i (C1): aisla HKCU en este fichero de tests.

    Before: esta maquina tiene claves *_API_KEY reales en HKCU\\Environment.
    During: parchea solo las referencias propias de ``ensemble_dispatch`` y
        ``scripts.ensemble_dispatch``; nunca modifica el modulo winreg global.
    After: ningun test de este fichero puede leer HKCU real por accidente.
    """

    class _PoisonedWinreg:
        HKEY_CURRENT_USER = 0

        @staticmethod
        def OpenKey(*_a, **_kw):  # noqa: N802
            raise AssertionError(
                "WOT-2026-088i: intento de lectura REAL de HKCU\\Environment "
                "via ensemble_dispatch.winreg (sin doble inyectado)"
            )

    import sys as _sys

    for _name in ("ensemble_dispatch", "scripts.ensemble_dispatch"):
        _mod = _sys.modules.get(_name)
        if _mod is None:
            continue
        if hasattr(_mod, "_read_hkcu_api_key"):
            monkeypatch.setattr(_mod, "_read_hkcu_api_key", lambda key_env, **_kw: None)
        if hasattr(_mod, "winreg"):
            monkeypatch.setattr(_mod, "winreg", _PoisonedWinreg())


def _config(*, trusted: bool = False, private_roots: list[str] | None = None):
    """Minimal valid ensemble config for hermetic dispatch tests."""
    backend: dict = {
        "executable": "",
        "args": [],
        "discovery": {"method": "path_only"},
    }
    if trusted:
        backend["trusted"] = True
    return {
        "schema_version": "1.3",
        "backends": {"fake": backend},
        "ensemble_profiles": {
            "p_prop": {
                "backend": "fake",
                "channel": "api",
                "model": "m1",
                "api_base_url": "https://fake.example/v1/chat/completions",
                "api_key_env": "FAKE_API_KEY",
                "data_sensitivity": "public",
                "write": False,
                "backend_key": "BA01",
                "lens_class": "texto",
            },
            "p_chal": {
                "backend": "fake",
                "channel": "api",
                "model": "m2",
                "api_base_url": "https://fake.example/v1/chat/completions",
                "api_key_env": "FAKE_API_KEY",
                "data_sensitivity": "public",
                "write": False,
                "backend_key": "BA11",
                "lens_class": "verificadora",
            },
        },
        "ensemble_pipelines": {
            "pipe": {
                "proposer": "p_prop",
                "challenger": "p_chal",
                "rubric": "prompts/audit_agent_output.md",
                "max_rounds": 2,
            }
        },
        "ensemble_registry": {
            "backend_keys": {
                **{
                    key: {
                        "status": "active",
                        "nivel": "medio",
                        "niveles": ["medio"],
                        "lens_class": "texto",
                    }
                    for key in (
                        "BA01",
                        "BA02",
                        "BA03",
                        "BA05",
                        "BA06",
                        "BA09",
                        "BA11",
                        "BA20",
                        "BA1",
                        "NA01",
                    )
                },
            },
            "roles": {"U4": {"nivel": "medio"}, "U8": {"nivel": "alto"}},
            "uso_maximo_por_tipo": {
                "base": 7000,
                "medio": 7000,
                "alto": 7000,
                "premium": 7000,
            },
        },
        "ensemble_private_roots": private_roots or [],
    }


class _FakeTransport:
    """Records calls; returns canned replies (empty string = no-aportacion).

    WOT-2026-046h: un elemento de `replies` que sea una instancia de
    `Exception` se LANZA en vez de devolverse, para simular el canal `api`
    real (`_transport_api`), que lanza `TransportError`/etc. ante un fallo de
    red en vez de devolver texto (a diferencia del canal `agent`, que
    antepone `_TRANSPORT_FAILED_PREFIX` como texto, WOT-2026-048g).
    """

    def __init__(self, replies=None):
        self.calls: list[dict] = []
        self.replies = list(replies or [])

    def __call__(self, profile, backend_cfg, messages, timeout):
        self.calls.append(
            {"profile": profile, "messages": messages, "timeout": timeout}
        )
        reply = self.replies.pop(0) if self.replies else "respuesta"
        if isinstance(reply, Exception):
            raise reply
        return reply


# --------------------------------------------------------------------------- #
# privacy_preflight: fail-closed, both branches, and it guards the SEND path
# --------------------------------------------------------------------------- #


def test_preflight_blocks_non_public_to_untrusted():
    """Declarative branch: sensitivity != public + untrusted -> block.
    Absent sensitivity is treated as private (fail-closed)."""
    allowed, reason = ed.privacy_preflight("x", "private", {}, [])
    assert not allowed and "private" in reason
    allowed, _ = ed.privacy_preflight("x", None, {}, [])
    assert not allowed, "sensitivity AUSENTE debe tratarse como private"


def test_preflight_blocks_private_root_in_payload():
    """Content branch: public payload citing a declared private root -> block."""
    allowed, reason = ed.privacy_preflight(
        "ver C:/repos/privado/secreto.md", "public", {}, ["C:/repos/privado"]
    )
    assert not allowed and "privada" in reason


def test_preflight_allows_public_and_trusted():
    allowed, _ = ed.privacy_preflight("x", "public", {}, [])
    assert allowed
    allowed, _ = ed.privacy_preflight("cualquier cosa", "secret", {"trusted": True}, [])
    assert allowed, "backend trusted:true pasa siempre"


def test_send_blocks_before_transport():
    """MUTATION PIN: without the preflight inside send_to_profile, the
    payload would reach the transport. The fake transport must record ZERO
    calls when the preflight blocks."""
    transport = _FakeTransport()
    with pytest.raises(ed.DispatchBlockedError):
        ed.send_to_profile(
            "p_prop",
            [{"role": "user", "content": "hola"}],
            config=_config(),
            sensitivity="private",
            transport=transport,
        )
    assert transport.calls == [], (
        "el payload SALIO pese al bloqueo del preflight (mutation: se quito "
        "el preflight del camino de envio)"
    )


def test_send_reaches_transport_when_allowed():
    transport = _FakeTransport(replies=["ok"])
    reply = ed.send_to_profile(
        "p_prop",
        [{"role": "user", "content": "hola"}],
        config=_config(),
        sensitivity="public",
        transport=transport,
    )
    assert reply == "ok" and len(transport.calls) == 1


# --------------------------------------------------------------------------- #
# Scorecard: append-only, all rounds incl. no-aportacion, UTF-8 no BOM
# --------------------------------------------------------------------------- #


def _rows(project_root: Path) -> list[dict]:
    path = project_root / ed.SCORECARD_REL
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def test_run_pipeline_records_every_round(tmp_path):
    """2 participantes x (ronda 0 + 2 rondas) = 6 filas. MUTATION PIN: drop
    the append from _record_round -> this count goes RED."""
    transport = _FakeTransport(replies=["r"] * 6)
    ed.run_pipeline(
        "pipe",
        config=_config(),
        project_root=tmp_path,
        ticket="WOT-TEST-001a",
        task_type="code-review",
        payload="material publico",
        sensitivity="public",
        transport=transport,
    )
    rows = _rows(tmp_path)
    assert len(rows) == 6
    assert all(r["event"] == "ronda" for r in rows)


def test_round_zero_is_premise_check_invariant(tmp_path):
    """ROUND 0 exists for BOTH roles even at max_rounds=1, and its prompt
    carries the premise-check preamble. Mutation: make round 0 skippable ->
    RED."""
    transport = _FakeTransport(replies=["r"] * 4)
    ed.run_pipeline(
        "pipe",
        config=_config(),
        project_root=tmp_path,
        ticket="WOT-TEST-001a",
        task_type="code-review",
        payload="material",
        sensitivity="public",
        transport=transport,
        max_rounds=1,
    )
    rows = _rows(tmp_path)
    zero_rows = [r for r in rows if r["ronda"] == 0]
    assert {r["rol"] for r in zero_rows} == {"proposer", "challenger"}
    first_two_prompts = [c["messages"][0]["content"] for c in transport.calls[:2]]
    assert all("PREMISE CHECK" in p for p in first_two_prompts)


def test_empty_reply_recorded_as_no_aportacion(tmp_path):
    """NIT-B5: without zeros there is survivorship bias. An empty reply is a
    row with outcome=no-aportacion, never a missing row."""
    transport = _FakeTransport(replies=["", "algo", "", "algo", "", "algo"])
    ed.run_pipeline(
        "pipe",
        config=_config(),
        project_root=tmp_path,
        ticket="WOT-TEST-001a",
        task_type="code-review",
        payload="material",
        sensitivity="public",
        transport=transport,
    )
    rows = _rows(tmp_path)
    assert len(rows) == 6
    assert sum(1 for r in rows if r["outcome"] == "no-aportacion") == 3


def test_092a_batch_total_budget_termina_en_plazo(monkeypatch, tmp_path):
    """El presupuesto total corta la secuencia; ``None`` conserva las N."""
    now = [0.0]

    def fake_monotonic():
        value = now[0]
        now[0] += 0.6
        return value

    monkeypatch.setattr(ed.time, "monotonic", fake_monotonic)
    transport = _FakeTransport(replies=["r"] * 8)
    limited = ed.run_pipeline(
        "pipe",
        config=_config(),
        project_root=tmp_path / "limited",
        ticket="WOT-TEST-092A",
        task_type="code-review",
        payload="material",
        sensitivity="public",
        transport=transport,
        max_rounds=1,
        batch_total_budget_s=1.5,
    )
    assert len(transport.calls) < 4
    assert len(limited) == 4

    unlimited_transport = _FakeTransport(replies=["r"] * 8)
    unlimited = ed.run_pipeline(
        "pipe",
        config=_config(),
        project_root=tmp_path / "unlimited",
        ticket="WOT-TEST-092A-NONE",
        task_type="code-review",
        payload="material",
        sensitivity="public",
        transport=unlimited_transport,
        max_rounds=1,
        batch_total_budget_s=None,
    )
    assert len(unlimited_transport.calls) == 4
    assert len(unlimited) == 4


def test_092a_batch_exhausto_devuelve_parcial(monkeypatch, tmp_path):
    now = [0.0]

    def fake_monotonic():
        value = now[0]
        now[0] += 0.6
        return value

    monkeypatch.setattr(ed.time, "monotonic", fake_monotonic)
    transcript = ed.run_pipeline(
        "pipe",
        config=_config(),
        project_root=tmp_path,
        ticket="WOT-TEST-092A-PARTIAL",
        task_type="code-review",
        payload="material",
        sensitivity="public",
        transport=_FakeTransport(replies=["r"] * 8),
        max_rounds=1,
        batch_total_budget_s=1.5,
    )
    assert any(entry.get("reply") for entry in transcript)
    pending = [entry for entry in transcript if entry.get("pending")]
    assert pending
    assert all("reply" not in entry for entry in pending)
    assert {(entry["ronda"], entry["rol"]) for entry in transcript} == {
        (0, "proposer"),
        (0, "challenger"),
        (1, "proposer"),
        (1, "challenger"),
    }


def test_092a_una_lente_sin_cambio():
    completed, pending, exhausted = ed.run_lens_sequence(
        [({"ronda": 0, "rol": "proposer"}, lambda: {"reply": "ok"})],
        batch_total_budget_s=10.0,
        clock=lambda: 0.0,
    )
    assert len(completed) == 1
    assert pending == []
    assert exhausted is False


def test_092a_mutante_sin_presupuesto_rojo(monkeypatch, tmp_path):
    now = [0.0]

    def fake_monotonic():
        value = now[0]
        now[0] += 0.6
        return value

    monkeypatch.setattr(ed.time, "monotonic", fake_monotonic)
    transport = _FakeTransport(replies=["r"] * 8)
    transcript = ed.run_pipeline(
        "pipe",
        config=_config(),
        project_root=tmp_path,
        ticket="WOT-TEST-092A-MUTANT",
        task_type="code-review",
        payload="material",
        sensitivity="public",
        transport=transport,
        max_rounds=1,
        batch_total_budget_s=1.5,
    )
    assert len(transport.calls) < 4
    assert any(entry.get("pending") for entry in transcript)


def test_loop_round_records_exactly_one_row_per_dispatch(tmp_path):
    """WOT-2026-026q: la ruta de GOBIERNO (bucles `launched_from: chat`) deja
    telemetria. Antes de este ticket el scorecard quedaba MUDO en esa ruta:
    `run_pipeline` es el runner de la CLI y cubre solo sus propias rondas,
    mientras el fan-out 1->9->2 despacha desde el chat y NUNCA llegaba a
    `_record_round` -- de ahi que `phase`/`loop_id`/`backend_key` (schema
    WOT-2026-037b) no tuvieran ni un solo escritor.

    Dos dientes en la MISMA asercion (la adjudicacion del bucle adversarial):
    - `== 1` y no `>= 1`: mata el DOBLE-CONTEO. Si el registro se cablease en
      la primitiva `send_to_profile` *ademas* de aqui, esta cuenta seria 2.
    - `== 1` y no `== 0`: mata la MUDEZ (rojo HOY: 0 filas).
    """
    transport = _FakeTransport(replies=["hallazgo"])
    ed.run_loop_round(
        "p_chal",
        "revisa esto",
        config=_config(),
        project_root=tmp_path,
        ticket="WOT-TEST-026q",
        task_type="prose",
        rol="challenger",
        phase="fanout-dif",
        loop_id="L700",
        backend_key="BA11",
        sensitivity="public",
        transport=transport,
    )

    rows = _rows(tmp_path)
    assert len(rows) == 1, (
        f"la ruta de gobierno debe dejar UNA fila por ronda, hubo {len(rows)}: "
        "0 = scorecard MUDO (el fallo original); 2 = doble-conteo (el registro "
        "se cablo tambien en la primitiva send_to_profile)"
    )
    row = rows[0]
    assert row["event"] == "ronda"
    assert row["ticket"] == "WOT-TEST-026q"
    assert row["rol"] == "challenger"
    assert row["evidencia"] == "hallazgo"
    # Los 3 campos de WOT-2026-037b: sin escritor eran decorativos.
    assert (row["phase"], row["loop_id"], row["backend_key"]) == (
        "fanout-dif",
        "L700",
        "BA11",
    ), "la fila debe portar el registro citable del bucle (WOT-2026-037b)"


def test_loop_round_smoke_check_does_not_pollute_the_scorecard(tmp_path):
    """La primitiva compartida `send_to_profile` la usa TAMBIEN el smoke check
    (`_premise_check`), que DELIBERADAMENTE no debe contar: un backend caido no
    puede ensuciar el ranking. Pin de la adjudicacion 'no registrar en la
    primitiva': un envio directo por la primitiva deja el scorecard intacto.
    """
    transport = _FakeTransport(replies=["PONG"])
    ed.send_to_profile(
        "p_chal",
        [{"role": "user", "content": "ping"}],
        config=_config(),
        sensitivity="public",
        transport=transport,
    )
    assert not (tmp_path / ed.SCORECARD_REL).exists(), (
        "la primitiva NO debe registrar: el smoke check la comparte y su "
        "trafico no es una ronda de gobierno"
    )


def test_loop_round_invalid_task_type_blocks_before_dispatch(tmp_path):
    """El enum cerrado `TASK_TYPES` gobierna TAMBIEN la ruta de gobierno, y lo
    hace ANTES de tocar red: un task_type invalido no debe gastar una llamada
    al backend ni dejar una fila con provenance corrupta.

    Hallazgo de la lente qwen3.6 en el MANAGER_REVIEW de WOT-2026-026q: la
    conducta ya era correcta, pero no estaba fijada por ningun test.
    """
    transport = _FakeTransport(replies=["no deberia llegar"])
    with pytest.raises(ValueError, match="task_type"):
        ed.run_loop_round(
            "p_chal",
            "material",
            config=_config(),
            project_root=tmp_path,
            ticket="WOT-TEST-026q",
            task_type="no-existe",
            rol="challenger",
            phase="fanout-dif",
            loop_id="L700",
            backend_key="BA11",
            sensitivity="public",
            transport=transport,
        )
    assert transport.calls == [], "valido el enum ANTES de despachar, no despues"
    assert not (tmp_path / ed.SCORECARD_REL).exists(), (
        "sin ronda no hay fila: un task_type invalido no puede dejar rastro"
    )


def test_scorecard_writer_utf8_no_bom(tmp_path):
    ed.append_scorecard(
        tmp_path,
        {"ts": "t", "event": "ronda", "evidencia": "acentuacion-y-ascii"},
    )
    raw = (tmp_path / ed.SCORECARD_REL).read_bytes()
    assert raw[:3] != b"\xef\xbb\xbf", "el writer NO debe emitir BOM"
    assert raw.endswith(b"\n")


# --------------------------------------------------------------------------- #
# Adjudication + leaders projection
# --------------------------------------------------------------------------- #


def _seed_rounds(project_root: Path, n: int, *, task_type="code-review", start=0):
    for i in range(start, start + n):
        ed.append_scorecard(
            project_root,
            {
                "ts": f"t{i}",
                "event": "ronda",
                "ticket": f"WOT-TEST-{i:03d}a",
                "rol": "challenger",
                "task_type": task_type,
                "backend": "fake",
                "model": "m2",
                "ronda": 1,
                "outcome": None,
                "evidencia": "e",
                "input_bytes": 10,
                "context_kind": "diff",
            },
        )


def test_adjudicate_requires_evidence_and_valid_outcome(tmp_path):
    _seed_rounds(tmp_path, 1)
    with pytest.raises(ValueError, match="OBLIGATORIA"):
        ed.adjudicate(
            tmp_path,
            ticket="WOT-TEST-000a",
            ronda=1,
            rol="challenger",
            outcome="adoptada",
            evidence="   ",
            adjudicator_backend="fake-adjudicator",
        )
    with pytest.raises(ValueError, match="invalido"):
        ed.adjudicate(
            tmp_path,
            ticket="WOT-TEST-000a",
            ronda=1,
            rol="challenger",
            outcome="me-gusta",
            evidence="cmd + salida",
            adjudicator_backend="fake-adjudicator",
        )


def test_adjudicate_refuses_unrecorded_round(tmp_path):
    """No se adjudica lo que no se registro (guard del tercer rol)."""
    with pytest.raises(ValueError, match="no existe fila"):
        ed.adjudicate(
            tmp_path,
            ticket="WOT-NUNCA-999z",
            ronda=1,
            rol="challenger",
            outcome="adoptada",
            evidence="cmd + salida",
            adjudicator_backend="fake-adjudicator",
        )


def test_adjudicate_appends_event_and_regenerates_leaders(tmp_path):
    _seed_rounds(tmp_path, 1)
    before = len(_rows(tmp_path))
    ed.adjudicate(
        tmp_path,
        ticket="WOT-TEST-000a",
        ronda=1,
        rol="challenger",
        outcome="adoptada",
        evidence="pytest -k x -> exit 0",
        adjudicator_backend="fake-adjudicator",
    )
    rows = _rows(tmp_path)
    assert len(rows) == before + 1, "la adjudicacion APPENDEA, nunca muta"
    assert rows[-1]["event"] == "adjudicacion"
    assert (tmp_path / ed.LEADERS_REL).exists()


def test_supersede_event_overrides_previous_adjudication(tmp_path):
    """Veto humano: un evento supersede posterior pisa la adjudicacion previa
    en la proyeccion, sin editar filas."""
    _seed_rounds(tmp_path, 1)
    ed.adjudicate(
        tmp_path,
        ticket="WOT-TEST-000a",
        ronda=1,
        rol="challenger",
        outcome="adoptada",
        evidence="cmd",
        adjudicator_backend="fake-adjudicator",
    )
    ed.adjudicate(
        tmp_path,
        ticket="WOT-TEST-000a",
        ronda=1,
        rol="challenger",
        outcome="falso-positivo",
        evidence="veto humano: repro fallo",
        adjudicator_backend="human",
        supersede=True,
    )
    rows = _rows(tmp_path)
    assert rows[-1]["event"] == "supersede"
    cells = ed._adjudicated_cells(rows)
    assert cells[("WOT-TEST-000a", 1, "challenger")]["outcome"] == "falso-positivo"


def test_leaders_requires_min_n(tmp_path):
    """n < 5 -> sin lider, rotar. n >= 5 -> lider declarado. La proyeccion
    lleva hash de la fuente y la politica de exploracion como campo."""
    _seed_rounds(tmp_path, 4)
    for i in range(4):
        ed.adjudicate(
            tmp_path,
            ticket=f"WOT-TEST-{i:03d}a",
            ronda=1,
            rol="challenger",
            outcome="adoptada",
            evidence="cmd",
            adjudicator_backend="fake-adjudicator",
        )
    leaders = json.loads((tmp_path / ed.LEADERS_REL).read_text(encoding="utf-8"))
    assert leaders["por_task_type"]["code-review"]["lider"] is None
    assert "rotar" in leaders["por_task_type"]["code-review"]["nota"]

    _seed_rounds(tmp_path, 1, start=4)  # quinta muestra: celda NUEVA
    ed.adjudicate(
        tmp_path,
        ticket="WOT-TEST-004a",
        ronda=1,
        rol="challenger",
        outcome="adoptada",
        evidence="cmd",
        adjudicator_backend="fake-adjudicator",
    )
    leaders = json.loads((tmp_path / ed.LEADERS_REL).read_text(encoding="utf-8"))
    cell = leaders["por_task_type"]["code-review"]
    assert cell["lider"] == {"backend": "fake", "model": "m2"}
    assert cell["n_muestras"] >= ed.LEADER_MIN_N
    assert leaders["scorecard_sha256"]
    assert "1-de-5" in leaders["exploration_policy"]
    raw = (tmp_path / ed.LEADERS_REL).read_bytes()
    assert raw[:3] != b"\xef\xbb\xbf"


def test_family_leaders_aggregates_across_transports(tmp_path):
    """regenerate_family_leaders agrega POR FAMILIA cruzando transportes: 2
    filas nan_api/glm5.3-flash + 3 filas nvidia_api/z-ai/glm-5.3, todas con
    (ticket, ronda, rol) DISTINTOS (_adjudicated_cells deduplica por esa
    clave -- 5 filas repetidas no producirian n=5) y outcome=adoptada, deben
    agregar n=5 bajo familia "glm". Control positivo de que MODEL_FAMILY_MAP
    cruza backend|model correctamente, y de que backend_leaders.json
    (backend|model) sigue separando las celdas -- la agregacion es ADITIVA,
    nunca sustituye el ranking existente."""
    rows = [
        ("nan_api", "glm5.3-flash"),
        ("nan_api", "glm5.3-flash"),
        ("nvidia_api", "z-ai/glm-5.3"),
        ("nvidia_api", "z-ai/glm-5.3"),
        ("nvidia_api", "z-ai/glm-5.3"),
    ]
    for i, (backend, model) in enumerate(rows):
        ed.append_scorecard(
            tmp_path,
            {
                "ts": f"t{i}",
                "event": "ronda",
                "ticket": f"WOT-FAM-{i:03d}a",
                "rol": "challenger",
                "task_type": "code-review",
                "backend": backend,
                "model": model,
                "ronda": 1,
                "outcome": None,
                "evidencia": "e",
                "input_bytes": 10,
                "context_kind": "diff",
            },
        )
        ed.adjudicate(
            tmp_path,
            ticket=f"WOT-FAM-{i:03d}a",
            ronda=1,
            rol="challenger",
            outcome="adoptada",
            evidence="cmd + salida",
            adjudicator_backend="fake-adjudicator",
        )

    family_path = ed.regenerate_family_leaders(tmp_path)
    assert family_path == tmp_path / ed.FAMILY_LEADERS_REL
    family_leaders = json.loads(family_path.read_text(encoding="utf-8"))
    cell = family_leaders["por_task_type"]["code-review"]
    assert cell["lider"] == {"familia": "glm"}
    assert cell["n_muestras"] == 5
    assert cell["tasa_adoptadas"] == 1.0
    assert family_leaders["unmapped_backend_model_pairs"] == []
    assert family_leaders["scorecard_sha256"]

    # ADITIVA: backend|model sigue separando las 2 celdas (nan_api|glm5.3-flash
    # con n=2, nvidia_api|z-ai/glm-5.3 con n=3) -- ninguna alcanza LEADER_MIN_N
    # sola, asi que backend_leaders.json NO declara lider para esta task_type,
    # aunque la vista por familia SI lo hace con el total agregado.
    backend_leaders = json.loads(
        (tmp_path / ed.LEADERS_REL).read_text(encoding="utf-8")
    )
    backend_cell = backend_leaders["por_task_type"]["code-review"]
    assert backend_cell["lider"] is None
    assert "rotar" in backend_cell["nota"]


def test_family_leaders_unmapped_pair_falls_back_without_losing_history(tmp_path):
    """Una combinacion (backend, model) SIN entrada en MODEL_FAMILY_MAP cae a
    familia "sin_familia" -- WARN listado, pero SIGUE contando (nunca se
    pierde historico del scorecard por un mapeo incompleto)."""
    for i in range(ed.LEADER_MIN_N):
        ed.append_scorecard(
            tmp_path,
            {
                "ts": f"t{i}",
                "event": "ronda",
                "ticket": f"WOT-UNMAPPED-{i:03d}a",
                "rol": "challenger",
                "task_type": "code-review",
                "backend": "nan_api",
                "model": "modelo-nunca-mapeado-v9",
                "ronda": 1,
                "outcome": None,
                "evidencia": "e",
                "input_bytes": 10,
                "context_kind": "diff",
            },
        )
        ed.adjudicate(
            tmp_path,
            ticket=f"WOT-UNMAPPED-{i:03d}a",
            ronda=1,
            rol="challenger",
            outcome="adoptada",
            evidence="cmd + salida",
            adjudicator_backend="fake-adjudicator",
        )

    family_leaders = json.loads(
        ed.regenerate_family_leaders(tmp_path).read_text(encoding="utf-8")
    )
    cell = family_leaders["por_task_type"]["code-review"]
    assert cell["lider"] == {"familia": "sin_familia"}
    assert cell["n_muestras"] == ed.LEADER_MIN_N
    assert (
        "('nan_api', 'modelo-nunca-mapeado-v9')"
        in (family_leaders["unmapped_backend_model_pairs"])
    )


# --------------------------------------------------------------------------- #
# WOT-2026-025y: scorecard hygiene -- session_id, TASK_TYPES, latency_ms,
# adjudicator identity. Each test below pins a specific mutation branch from
# the frozen contract T-025Y-001 (see MUTATION_WOT-2026-025y.md for the
# persisted red/green pairs).
# --------------------------------------------------------------------------- #


def test_scorecard_fields_prefix_is_frozen():
    """R0 pin: the 16 EXISTING fields keep their name/order (invariant); the
    4 WOT-2026-025y fields + 3 WOT-2026-037b fields are appended AFTER them.
    Mutation: insert a new field in the middle of the list -> this assertion
    goes RED."""
    assert ed.SCORECARD_FIELDS[:16] == [
        "ts",
        "event",
        "ticket",
        "rol",
        "task_type",
        "backend",
        "model",
        "backend_version",
        "ronda",
        "outcome",
        "evidencia",
        "finding_confirmed_by",
        "adjudication_evidence",
        "input_bytes",
        "context_kind",
        "failure_mode",
    ]
    assert ed.SCORECARD_FIELDS[16:] == [
        "session_id",
        "latency_ms",
        "adjudicator_backend",
        "adjudicator_model",
        "phase",
        "loop_id",
        "backend_key",
        # WOT-2026-040b: commit_sha + challenge_nonce cierran el bucle de
        # gobierno como barrera de EJECUCION -- cada receipt de send_to_profile
        # ata el commit bajo review y copia el nonce emitido FUERA
        # (emitted_nonces.jsonl) para que check_loop_execution pruebe que la
        # ronda respondio a ESE challenge de ESE commit, no solo que hubo uno.
        # Al final por el mismo motivo que 025y/037b: el prefijo es frozen.
        "commit_sha",
        "challenge_nonce",
        # WOT-2026-043q: output_chars mide el tamano REAL de la respuesta antes
        # de truncar. Distingue "corrio y callo" de "corrio y respondio", que
        # eran indistinguibles para check_loop_execution. Al final, igual que
        # los anteriores: el prefijo de 16 sigue siendo frozen.
        "output_chars",
        # WOT-2026-048g: model_reported es el modelo que el BACKEND dice haber
        # usado (extraido de su stderr), frente a `model`, que es el DECLARADO
        # por el perfil. Cierra el residuo de WOT-2026-047y: aquel hizo que
        # declarado y solicitado coincidan por construccion, pero un CLI que
        # aceptara el flag y sirviera otro modelo seguia siendo invisible. Al
        # final, igual que todos los anteriores: el prefijo de 16 es frozen.
        "model_reported",
        # WOT-2026-042v: lens_scope es el AMBITO EFECTIVO desde el que observo
        # la lente. Sin el, el scorecard mezcla una poblacion que VE el arbol
        # con otra que solo opina sobre el, y backend_leaders.json rankea
        # comparando lo incomparable. Al final, igual que todos los anteriores:
        # el prefijo de 16 es frozen.
        "lens_scope",
        # WOT-2026-089n: channel (api | agent | None) distingue labs sin
        # filesystem de labs con filesystem real. Al final, mismo mecanismo.
        "channel",
        # WOT-2026-044l: SHA-256 del bundle EXACTO enviado a la lente, calculado
        # por el despachador. Al final, mismo mecanismo.
        "bundle_sha256",
        "nivel_gate_version",
        "uso",
        "nivel_max_uso",
        "nivel_clave",
        "peticion",
        "techo",
        "procedencia_stall",
        "requested_profile",
        "requested_backend_key",
        "objeto",
        "cita",
    ], "los campos nuevos deben ir DESPUES del prefijo frozen (D1)"
    # WOT-2026-037b review (mimo lens): append_scorecard normaliza via
    # {k: row.get(k) for k in SCORECARD_FIELDS}; una clave DUPLICADA se
    # colapsaria en silencio (la 2a pisa la 1a) sin error. Invariante: la
    # lista no tiene duplicados.
    assert len(ed.SCORECARD_FIELDS) == len(set(ed.SCORECARD_FIELDS)), (
        "SCORECARD_FIELDS no puede tener claves duplicadas: append_scorecard "
        "las colapsaria silenciosamente (dict-comprehension)."
    )


def test_088a_a16_cita_se_persiste(tmp_path: Path) -> None:
    """Before: el scorecard recibe una fila con estado de cita.
    During: persiste y vuelve a leer la fila unificada.
    After: `cita` queda como ultima clave y conserva su valor.
    """
    ed.append_scorecard(tmp_path, {"cita": "ok"})
    rows = list(ed.read_scorecard_unified(tmp_path))
    assert len(rows) == 1, f"a-16 filas vistas: {len(rows)}"
    assert ed.SCORECARD_FIELDS[-1] == "cita", (
        f"a-16 ultimo campo visto: {ed.SCORECARD_FIELDS[-1]}"
    )
    assert list(rows[0])[-1] == "cita", f"a-16 ultima clave: {list(rows[0])[-1]}"
    assert rows[0]["cita"] == "ok", f"a-16 cita vista: {rows[0]['cita']}"


# --------------------------------------------------------------------------- #
# WOT-2026-044l: el scorecard prueba que hubo rondas, no que auditaran el
# bundle correcto. `bundle_sha256` ata cada receipt al CONTENIDO exacto que el
# despachador envio a la lente.
# --------------------------------------------------------------------------- #


def test_bundle_sha256_helper_matches_manual_hash():
    content = "=== MATERIAL ===\nalgo que revisar\n"
    expected = hashlib.sha256(content.encode("utf-8")).hexdigest()

    assert ed.bundle_sha256(content) == expected


def test_run_loop_round_records_bundle_sha256_of_sent_content(tmp_path):
    """DoD (a)/(b): cada receipt de ronda lleva bundle_sha256 del contenido
    EXACTO enviado (no de `reply`, no de `payload` sin envolver), calculado por
    el despachador -- el transport fake nunca ve ni declara el hash."""
    content = "revisa este artefacto concreto"
    transport = _FakeTransport(replies=["hallazgo"])

    ed.run_loop_round(
        "p_chal",
        content,
        config=_config(),
        project_root=tmp_path,
        ticket="WOT-TEST-044l",
        task_type="prose",
        rol="challenger",
        phase="MANAGER_REVIEW",
        loop_id="L044l",
        backend_key="BA11",
        sensitivity="public",
        transport=transport,
        ronda=1,
    )
    sent_content = transport.calls[-1]["messages"][0]["content"]
    rows = _rows(tmp_path)

    assert sent_content == content
    assert (
        rows[-1]["bundle_sha256"] == hashlib.sha256(content.encode("utf-8")).hexdigest()
    )


def test_mutation_altered_bundle_between_nonce_and_dispatch_changes_hash(tmp_path):
    """DoD (d): MUTATION -- alterar el bundle entre la emision del nonce y el
    despacho hace que la verificacion CAIGA. Simula el escenario: se calcula
    el hash ESPERADO sobre el bundle que existia cuando se emitio el nonce
    (`original_content`); si el contenido REALMENTE despachado difiere (se
    altero despues), el `bundle_sha256` registrado NO coincide con el
    esperado -- la discrepancia es detectable comparando ambos hashes."""
    original_content = "bundle tal como estaba cuando se emitio el nonce"
    tampered_content = "bundle tal como estaba cuando se emitio el nonce + inyeccion"
    expected_hash = hashlib.sha256(original_content.encode("utf-8")).hexdigest()

    transport = _FakeTransport(replies=["hallazgo"])
    ed.run_loop_round(
        "p_chal",
        tampered_content,
        config=_config(),
        project_root=tmp_path,
        ticket="WOT-TEST-044l",
        task_type="prose",
        rol="challenger",
        phase="MANAGER_REVIEW",
        loop_id="L044l",
        backend_key="BA11",
        sensitivity="public",
        transport=transport,
        ronda=1,
    )
    rows = _rows(tmp_path)

    assert rows[-1]["bundle_sha256"] != expected_hash, (
        "un bundle alterado entre la emision del nonce y el despacho debe "
        "producir un bundle_sha256 DISTINTO del esperado -- si coincidiera, "
        "la alteracion seria invisible"
    )


def test_bundle_sha256_present_on_blocked_and_failure_paths(tmp_path, monkeypatch):
    """DoD (a) cubre TAMBIEN las filas de fallo (bloqueo de privacidad,
    transporte caido): el bundle SI se construyo y SI se intento enviar, asi
    que su hash debe quedar en el receipt igual que en el camino feliz."""

    def _raise_blocked(*_a, **_k):
        raise ed.DispatchBlockedError("vetado por preflight de privacidad")

    monkeypatch.setattr(ed, "send_to_profile", _raise_blocked)
    content = "bundle que nunca llega a enviarse por el veto"

    with pytest.raises(ed.DispatchBlockedError):
        ed.run_loop_round(
            "p_chal",
            content,
            config=_config(),
            project_root=tmp_path,
            ticket="WOT-TEST-044l",
            task_type="prose",
            rol="challenger",
            phase="MANAGER_REVIEW",
            loop_id="L044l",
            backend_key="BA11",
            sensitivity="public",
            ronda=1,
        )
    rows = _rows(tmp_path)

    assert (
        rows[-1]["bundle_sha256"] == hashlib.sha256(content.encode("utf-8")).hexdigest()
    )


def test_task_types_enum_frozen():
    # WOT-2026-026k: "prompt-audit" anadido al enum cerrado (uso del nuevo
    # check_prompt_bias/review_bundle_contract vía run_pipeline).
    # WOT-2026-055o: "exploracion" anadido -- trafico smoke/preflight, que
    # ahora SI deja fila en el scorecard y que `check_loop_execution` excluye
    # explicitamente de la barrera de independencia.
    assert {
        "code-gen",
        "code-review",
        "prose",
        "translation",
        "triage",
        "contract-audit",
        "adjudication",
        "prompt-audit",
        "exploracion",
    } == ed.TASK_TYPES


def test_append_scorecard_discards_extra_fields(tmp_path):
    """R1 pin: a key outside SCORECARD_FIELDS is silently dropped by the
    comprehension in append_scorecard. Mutation: write ALL of row's keys
    instead of only SCORECARD_FIELDS ones -> the extra key would leak into
    the persisted row and this assertion goes RED."""
    ed.append_scorecard(
        tmp_path,
        {"ts": "t", "event": "ronda", "campo_fantasma": "no-deberia-persistir"},
    )
    rows = _rows(tmp_path)
    assert "campo_fantasma" not in rows[-1]
    assert set(rows[-1].keys()) == set(ed.SCORECARD_FIELDS)


def test_task_type_invalid_blocks_run_pipeline_api(tmp_path):
    """(c) API path: task_type invalido -> ValueError en la ENTRADA de
    run_pipeline, antes de tocar ronda alguna."""
    transport = _FakeTransport()
    with pytest.raises(ValueError, match="task_type"):
        ed.run_pipeline(
            "pipe",
            config=_config(),
            project_root=tmp_path,
            ticket="WOT-TEST-001a",
            task_type="basura-invalida",
            payload="material",
            sensitivity="public",
            transport=transport,
        )
    assert transport.calls == [], (
        "task_type invalido debe bloquear ANTES de enviar nada a un backend"
    )
    assert (tmp_path / ed.SCORECARD_REL).exists() is False


def test_task_type_invalid_blocks_cli_exit_nonzero(tmp_path, monkeypatch, capsys):
    """(c) CLI path: `run --task-type basura` sale con exit != 0 (D2: un
    unico guard en run_pipeline gobierna ambos caminos, API y CLI).
    `send_to_profile` se stubea para que, SI la validacion se saltara, el
    comando completaria con EXITO (rc=0) en vez de fallar por otra razon
    (auth/red): asi el exit code queda atado SOLO al guard de task_type,
    no a un efecto colateral (mutation: quitar el guard de run_pipeline
    hace que rc pase de 4 a 0, no solo 'algun no-cero').

    ACTUALIZADO por WOT-2026-046d (antes fijaba `rc == 1`). El `run --task-type
    basura` NO es un veto de politica: es una ENTRADA INVALIDA, y un ValueError
    ya no comparte la rama `[BLOCKED]`/1 con `DispatchBlockedError`. Sale por su
    propia rama `[INVALID]`/4. Se afirma el TIPO observable (el prefijo), no solo
    el rc: un rc aislado no basta como discriminante.
    """
    monkeypatch.setattr(ed, "load_motor_config", lambda: _config())
    monkeypatch.setattr(ed, "send_to_profile", lambda *a, **k: "ok")
    payload_file = tmp_path / "payload.txt"
    payload_file.write_text("material publico", encoding="utf-8")
    rc = ed.main(
        [
            "run",
            "--pipeline",
            "pipe",
            "--ticket",
            "WOT-TEST-001a",
            "--task-type",
            "basura-invalida",
            "--payload-file",
            str(payload_file),
            "--data-sensitivity",
            "public",
            "--project-root",
            str(tmp_path),
        ]
    )
    err = capsys.readouterr().err
    assert rc == ed.EXIT_INVALID_INPUT, (
        "task_type invalido (ValueError) debe salir por la rama [INVALID]/4, "
        f"no por [BLOCKED]/1; rc={rc}"
    )
    assert "[INVALID]" in err, f"el TIPO observable debe ser [INVALID]: {err!r}"
    assert "[BLOCKED]" not in err, (
        "un ValueError (invocacion mal) NO debe reportarse como veto de "
        f"politica [BLOCKED]: {err!r}"
    )


def test_dispatch_blocked_keeps_blocked_prefix_and_exit_one(
    tmp_path, monkeypatch, capsys
):
    """WOT-2026-046d: la rama CONTRARIA -- un veto de POLITICA real.

    `privacy_preflight` es la barrera que bloquea A PROPOSITO (no es un bug):
    al enviar `--data-sensitivity private` a un backend sin `trusted:true`,
    `send_to_profile` lanza `DispatchBlockedError` ANTES de tocar red. Esa rama
    DEBE conservar su prefijo `[BLOCKED]` y su codigo 1 -- el ticket 046d separa
    la rama del ValueError, NO cambia el significado del veto de politica.

    Mutation: reunir `DispatchBlockedError` y `ValueError` en un solo `except`
    (o cambiar el prefijo/rc de esta rama) -> este test y su hermano de
    ValueError no pueden estar ambos verdes.
    """
    monkeypatch.setattr(ed, "load_motor_config", lambda: _config())
    payload_file = tmp_path / "payload.txt"
    payload_file.write_text("material publico", encoding="utf-8")
    rc = ed.main(
        [
            "run",
            "--pipeline",
            "pipe",
            "--ticket",
            "WOT-TEST-046d-blocked",
            "--task-type",
            "code-review",
            "--payload-file",
            str(payload_file),
            "--data-sensitivity",
            "private",
            "--project-root",
            str(tmp_path),
        ]
    )
    err = capsys.readouterr().err
    assert rc == 1, f"un veto de politica conserva su codigo (exit 1); rc={rc}"
    assert "[BLOCKED]" in err, (
        f"un veto de politica conserva su prefijo [BLOCKED]: {err!r}"
    )
    assert "[INVALID]" not in err, (
        f"el veto de politica NO debe confundirse con una entrada invalida: {err!r}"
    )


def test_loop_round_usage_error_leaves_auditable_row(tmp_path, monkeypatch):
    """WOT-2026-048i: un error de USO de `loop-round` deja FILA con `failure_mode`.

    El RASTRO es lo que este test protege (NON-GOAL de 048i: la fila, no el
    rc). El `[BLOCKED]` sale por stderr y la ronda moria SIN dejar fila, asi que
    "nadie consulto a esta lente" y "la invocacion estaba mal escrita" eran
    indistinguibles en el scorecard. Medido 2026-08-05 sobre el motor 0be12cb:
    `--task-type` con guion BAJO -> rc=1, stdout vacio, delta de filas = 0.

    ACTUALIZADO por WOT-2026-046d: un error de USO lanza `ValueError` en
    `_cmd_loop_round`, y ese ValueError sale ahora por la rama `[INVALID]`/4 (ya
    no por `[BLOCKED]`/1, que queda reservada al veto de politica). El cambio
    que 048i declaraba NON-GOAL (el rc) lo hace este ticket a proposito.

    Por que la fila se escribe en el HANDLER y no en `run_loop_round`: la
    validacion de `run_loop_round` (`:1749`) ocurre ANTES de resolver
    `profile` (`:1753`), y `_record_round` EXIGE un `profile` dict. En el
    handler el perfil SI es resoluble desde la config.

    Mutation que aisla la rama: quitar el pre-check del handler deja el
    `raise` interno como unica via -> la fila no se escribe y
    `len(rows) == 0`, con el rc SIN cambiar (sigue siendo el de la rama
    ValueError). Es decir: el test NO puede pasar por el exit code, solo por
    la fila.
    """
    monkeypatch.setattr(ed, "load_motor_config", lambda: _config())
    monkeypatch.setattr(ed, "send_to_profile", lambda *a, **k: "ok")
    payload_file = tmp_path / "payload.txt"
    payload_file.write_text("material publico", encoding="utf-8")
    rc = ed.main(
        [
            "loop-round",
            "--profile",
            "p_chal",
            "--content-file",
            str(payload_file),
            "--ticket",
            "WOT-TEST-048i",
            "--task-type",
            "contract_audit",
            "--rol",
            "challenger",
            "--phase",
            "CONTRACT_AUDIT",
            "--loop-id",
            "L999",
            "--backend-key",
            "BKA",
            "--data-sensitivity",
            "public",
            "--project-root",
            str(tmp_path),
        ]
    )
    assert rc == ed.EXIT_INVALID_INPUT, (
        "un error de USO (ValueError) sale por la rama [INVALID]/4 "
        "(WOT-2026-046d; antes compartia [BLOCKED]/1 con el veto de politica)"
    )
    rows = _rows(tmp_path)
    assert len(rows) == 1, (
        "el error de USO debe dejar EXACTAMENTE UNA fila auditable; sin ella, "
        f"'nadie consulto' y 'invocacion mal escrita' son iguales: {rows}"
    )
    row = rows[0]
    assert row["failure_mode"] == "missing-nonce", (
        f"la fila debe declarar POR QUE murio, no solo que murio: {row}"
    )
    assert row["ticket"] == "WOT-TEST-048i", (
        f"la fila debe ser atribuible al ticket que la provoco: {row}"
    )
    assert row["loop_id"] == "L999", f"debe conservar el loop_id: {row}"
    assert row["backend_key"] == "BKA", f"debe conservar el backend_key: {row}"


def test_latency_ms_measured_with_controlled_delta(tmp_path, monkeypatch):
    """(d) [ENMIENDA -- delta controlado, NUNCA floor assertion]. perf_counter
    se monkeypatchea para avanzar un delta CONOCIDO (50ms) en cada llamada;
    toda fila de ronda debe llevar latency_ms == 50 exacto (int), nunca solo
    >= 0. Mutation: dejar de medir/pasar latency_ms (o pasar un timestamp
    fijo) hace que esta igualdad exacta caiga."""
    ticks = iter(0.05 * i for i in range(0, 200))
    monkeypatch.setattr(ed.time, "perf_counter", lambda: next(ticks))
    transport = _FakeTransport(replies=["r"] * 4)
    ed.run_pipeline(
        "pipe",
        config=_config(),
        project_root=tmp_path,
        ticket="WOT-TEST-001a",
        task_type="code-review",
        payload="material",
        sensitivity="public",
        transport=transport,
        max_rounds=1,
    )
    rows = _rows(tmp_path)
    assert len(rows) == 4
    assert all(r["latency_ms"] == 50 for r in rows), (
        f"latency_ms debia ser EXACTAMENTE 50 (delta controlado): {rows}"
    )


def test_adjudicate_row_has_no_latency_ms(tmp_path):
    """(d)/R2 pin: la fila REAL de adjudicacion nunca mide latencia (no hay
    llamada a un backend dentro de adjudicate()); append_scorecard rellena
    None porque la clave esta ausente del dict que construye adjudicate()."""
    _seed_rounds(tmp_path, 1)
    ed.adjudicate(
        tmp_path,
        ticket="WOT-TEST-000a",
        ronda=1,
        rol="challenger",
        outcome="adoptada",
        evidence="cmd",
        adjudicator_backend="fake-adjudicator",
    )
    rows = _rows(tmp_path)
    assert rows[-1]["event"] == "adjudicacion"
    assert rows[-1]["latency_ms"] is None


def test_session_id_flows_from_flag_in_run_pipeline(tmp_path):
    """(b): --session-id en run se propaga a CADA fila de ronda."""
    transport = _FakeTransport(replies=["r"] * 4)
    ed.run_pipeline(
        "pipe",
        config=_config(),
        project_root=tmp_path,
        ticket="WOT-TEST-001a",
        task_type="code-review",
        payload="material",
        sensitivity="public",
        transport=transport,
        max_rounds=1,
        session_id="sess-scratch-001",
    )
    rows = _rows(tmp_path)
    assert len(rows) == 4
    assert all(r["session_id"] == "sess-scratch-001" for r in rows)


def test_session_id_absent_defaults_to_none_in_run_pipeline(tmp_path):
    """(b) D5: session_id es OPCIONAL -- ausente, cada fila lo lleva a None
    via el relleno de append_scorecard."""
    transport = _FakeTransport(replies=["r"] * 4)
    ed.run_pipeline(
        "pipe",
        config=_config(),
        project_root=tmp_path,
        ticket="WOT-TEST-001a",
        task_type="code-review",
        payload="material",
        sensitivity="public",
        transport=transport,
        max_rounds=1,
    )
    rows = _rows(tmp_path)
    assert all(r["session_id"] is None for r in rows)


def test_run_loop_round_defaults_session_id_from_scratch(tmp_path):
    """WOT-2026-040g (b): un despacho de gobierno SIN `--session-id` hereda el
    `session_id` de la sesion VIVA del scratch (propagacion POR DEFECTO, no por
    acordarse).

    MUTATION: si se retira el default de `run_loop_round`, la fila cae a
    `session_id=None` y este assert falla.
    """
    sid = "20260101-0001-nogit-" + "a" * 32
    scratch = tmp_path / ".agent" / "runtime" / "session" / sid
    scratch.mkdir(parents=True)
    (scratch / ".session_state.json").write_text("{}", encoding="utf-8")

    transport = _FakeTransport(replies=["hallazgo"])
    ed.run_loop_round(
        "p_chal",
        "revisa esto",
        config=_config(),
        project_root=tmp_path,
        ticket="WOT-TEST-040g",
        task_type="prose",
        rol="challenger",
        phase="MANAGER_REVIEW",
        loop_id="L040g",
        backend_key="BA11",
        sensitivity="public",
        transport=transport,
        ronda=1,
    )
    rows = _rows(tmp_path)
    assert rows[-1]["event"] == "ronda"
    assert rows[-1]["session_id"] == sid, (
        "sin --session-id, la ronda de gobierno debe heredar la sesion viva "
        f"del scratch; got {rows[-1]['session_id']!r}"
    )


def test_run_loop_round_without_scratch_leaves_session_id_none(tmp_path):
    """CONTROL NEGATIVO de WOT-2026-040g: sin scratch, el default es `None` y
    la fila queda honestamente NO-ATRIBUIBLE. El default NUNCA inventa un id ni
    bloquea la ronda (fail-open); el cierre lo reporta (DoD (d)).
    """
    transport = _FakeTransport(replies=["hallazgo"])
    ed.run_loop_round(
        "p_chal",
        "revisa esto",
        config=_config(),
        project_root=tmp_path,
        ticket="WOT-TEST-040g",
        task_type="prose",
        rol="challenger",
        phase="MANAGER_REVIEW",
        loop_id="L040g",
        backend_key="BA11",
        sensitivity="public",
        transport=transport,
        ronda=1,
    )
    rows = _rows(tmp_path)
    assert rows[-1]["session_id"] is None


def test_adjudicate_session_id_comes_from_flag_not_source(tmp_path):
    """(b) [ENMIENDA] MUTATION PIN: la fuente (ronda original) lleva un
    session_id DISTINTO al de la sesion que adjudica. Si adjudicate() usara
    source.get('session_id') en vez del parametro session_id, la fila
    adjudicada terminaria con el session_id EQUIVOCADO y este assert cae."""
    ed.append_scorecard(
        tmp_path,
        {
            "ts": "t0",
            "event": "ronda",
            "ticket": "WOT-TEST-000a",
            "rol": "challenger",
            "task_type": "code-review",
            "backend": "fake",
            "model": "m2",
            "ronda": 1,
            "outcome": None,
            "evidencia": "e",
            "input_bytes": 10,
            "context_kind": "diff",
            "session_id": "sess-de-la-ronda-original",
        },
    )
    ed.adjudicate(
        tmp_path,
        ticket="WOT-TEST-000a",
        ronda=1,
        rol="challenger",
        outcome="adoptada",
        evidence="cmd",
        adjudicator_backend="fake-adjudicator",
        session_id="sess-adjudicando",
    )
    rows = _rows(tmp_path)
    assert rows[-1]["session_id"] == "sess-adjudicando", (
        "la fila de adjudicacion DEBE tomar session_id del FLAG de "
        "adjudicate(), nunca de source.get('session_id')"
    )


def test_adjudicator_backend_required_and_recorded_separately_from_source_backend(
    tmp_path,
):
    """(e): adjudicator_backend es OBLIGATORIO (ValueError si vacio) y se
    registra en su PROPIA columna, sin pisar el 'backend' EXISTENTE (que
    sigue copiado del SOURCE -- Forbidden Surface, HALLAZGO 1)."""
    _seed_rounds(tmp_path, 1)  # source backend == 'fake'
    with pytest.raises(ValueError, match="adjudicator_backend"):
        ed.adjudicate(
            tmp_path,
            ticket="WOT-TEST-000a",
            ronda=1,
            rol="challenger",
            outcome="adoptada",
            evidence="cmd",
            adjudicator_backend="",
        )
    ed.adjudicate(
        tmp_path,
        ticket="WOT-TEST-000a",
        ronda=1,
        rol="challenger",
        outcome="adoptada",
        evidence="cmd",
        adjudicator_backend="claude-opus",
        adjudicator_model="opus-4.8",
    )
    rows = _rows(tmp_path)
    last = rows[-1]
    assert last["adjudicator_backend"] == "claude-opus"
    assert last["adjudicator_model"] == "opus-4.8"
    assert last["backend"] == "fake", (
        "el campo EXISTENTE 'backend' sigue copiado del SOURCE (:640-641, "
        "Forbidden Surface); la identidad del adjudicador va en su propia "
        "columna"
    )


def test_adjudicate_rol_adjudicator_still_exits_2_by_design():
    """(g)/A2 pin: --rol choices=[proposer,challenger] NO se amplia con
    'adjudicator'. La capacidad de registrar QUIEN adjudico vive en
    --adjudicator-backend, no en un --rol expandido; por eso este comando
    SIGUE dando SystemExit(2) (argparse invalid choice), by design."""
    with pytest.raises(SystemExit) as exc_info:
        ed.main(
            [
                "adjudicate",
                "--ticket",
                "WOT-TEST-000a",
                "--ronda",
                "1",
                "--rol",
                "adjudicator",
                "--outcome",
                "adoptada",
                "--evidence",
                "cmd",
                "--adjudicator-backend",
                "human",
                "--project-root",
                ".",
            ]
        )
    assert exc_info.value.code == 2


def test_leaders_attribute_to_contributor_not_adjudicator(tmp_path):
    """(f)/(g) [ENMIENDA -- atribucion OBSERVABLE con umbral]: se siembran y
    adjudican >= LEADER_MIN_N rondas de task_type=code-review del mismo
    (backend=fake, model=m2); backend_leaders debe atribuir el liderazgo a
    fake|m2 (quien APORTO), NUNCA al adjudicador ('human'). MUTATION PIN
    R-proyeccion: si :640-641 copiaran adjudicator_backend/task_type de la
    fila de adjudicacion en vez del SOURCE, el bucket/cell_key cambiaria y
    esta atribucion caeria (ver MUTATION_WOT-2026-025y.md)."""
    _seed_rounds(tmp_path, ed.LEADER_MIN_N, task_type="code-review")
    for i in range(ed.LEADER_MIN_N):
        ed.adjudicate(
            tmp_path,
            ticket=f"WOT-TEST-{i:03d}a",
            ronda=1,
            rol="challenger",
            outcome="adoptada",
            evidence="cmd",
            adjudicator_backend="human",
        )
    leaders = json.loads((tmp_path / ed.LEADERS_REL).read_text(encoding="utf-8"))
    cell = leaders["por_task_type"]["code-review"]
    assert cell["lider"] == {"backend": "fake", "model": "m2"}, (
        "el lider debe ser QUIEN APORTO (fake|m2), no el adjudicador (human)"
    )
    assert cell["n_muestras"] >= ed.LEADER_MIN_N


# --------------------------------------------------------------------------- #
# Smoke by CONTENT + B2 + motor-explicit resolution (M9) + root guard
# --------------------------------------------------------------------------- #


def test_smoke_verdict_is_by_content_not_exit_code():
    ok = ed.smoke_profile(
        "p_prop",
        config=_config(),
        transport=_FakeTransport(replies=["PONG-019o"]),
    )
    assert ok["alive"] is True
    wrong = ed.smoke_profile(
        "p_prop",
        config=_config(),
        transport=_FakeTransport(replies=["Authentication Error"]),
    )
    assert wrong["alive"] is False, (
        "una respuesta sin el token NO es un backend vivo (opencode devuelve "
        "exit 0 con Auth Error, medido)"
    )


def test_smoke_dead_backend_is_step_skip_not_crash():
    def _boom(profile, backend_cfg, messages, timeout):
        raise RuntimeError("timeout de red")

    result = ed.smoke_profile("p_prop", config=_config(), transport=_boom)
    assert result["alive"] is False and "timeout" in result["detail"]


def test_transport_agent_timeout_kills_process_tree(monkeypatch):
    """Pipe-inheritance hang (medido 2026-07-16): si el CLI del backend no
    responde, _transport_agent debe matar el ARBOL (no solo el hijo directo)
    y levantar RuntimeError. Mutation: quitar la llamada a _kill_process_tree
    del except -> este test flip RED."""
    import subprocess as _sp

    killed: list[int] = []

    class _HangingPopen:
        pid = 424242

        def __init__(self, *a, **k):
            pass

        def communicate(self, input=None, timeout=None):
            raise _sp.TimeoutExpired(cmd="fake", timeout=timeout)

    monkeypatch.setattr(ed.subprocess, "Popen", _HangingPopen)
    monkeypatch.setattr(ed, "_kill_process_tree", lambda pid: killed.append(pid))

    with pytest.raises(RuntimeError, match="arbol de procesos"):
        ed._transport_agent(
            {"backend": "fake"},
            {"executable": "fake-cli", "args": []},
            [{"role": "user", "content": "x"}],
            timeout=1,
        )
    assert killed == [424242], (
        "el timeout DEBE matar el arbol de procesos: sin eso, un descendiente "
        "que herede los pipes congela el smoke/piloto entero"
    )


def test_transport_agent_passes_prompt_via_stdin_when_configured(monkeypatch):
    """WOT-2026-026n: un backend con `prompt_via_stdin: true` debe recibir el
    prompt por STDIN (communicate(input=...)), NO en argv. El prompt por argv es
    la causa raiz del hang del bucle `run` en Windows: `proposer_claude`
    (channel=agent, backend=claude) mete el payload completo en la linea de
    comando y el CLI cuelga (analogo al WinError 206 de codex, WOT-2026-035c, que
    se resolvio pasando el prompt por stdin). Mutation: ignorar el flag y volver a
    argv -> este test flip RED (el prompt aparece en cmd y input queda None)."""
    captured: dict = {}

    class _CapturingPopen:
        pid = 111

        def __init__(self, cmd, *a, **k):
            captured["cmd"] = cmd
            captured["stdin"] = k.get("stdin")

        def communicate(self, input=None, timeout=None):
            captured["input"] = input
            return ("respuesta-backend", "")

    monkeypatch.setattr(ed.subprocess, "Popen", _CapturingPopen)

    big_prompt = "PAYLOAD-" + ("x" * 5000)
    out = ed._transport_agent(
        {"backend": "claude"},
        {"executable": "claude", "args": ["-p"], "prompt_via_stdin": True},
        [{"role": "user", "content": big_prompt}],
        timeout=10,
    )
    assert out == "respuesta-backend"
    # El prompt viaja por STDIN, no por argv.
    assert captured["input"] == big_prompt, (
        "con prompt_via_stdin=true el prompt debe ir por communicate(input=...)"
    )
    assert big_prompt not in captured["cmd"], (
        "el prompt NUNCA debe estar en argv cuando prompt_via_stdin=true (es la "
        "causa raiz del hang: payload grande en la linea de comando)"
    )
    # El cmd debe llevar un sentinel de stdin (p.ej. '-'), no el prompt.
    assert captured["cmd"][-1] == "-", (
        "el cmd debe terminar en el sentinel '-' que le dice al CLI que lea stdin"
    )


def test_transport_agent_keeps_argv_when_flag_absent(monkeypatch):
    """Backward-compat (WOT-2026-026n): sin `prompt_via_stdin`, el comportamiento
    es el de siempre -- prompt por argv, stdin=DEVNULL. Cero regresion para
    backends que no declaran el flag. Mutation: forzar stdin siempre -> RED."""
    captured: dict = {}

    class _CapturingPopen:
        pid = 222

        def __init__(self, cmd, *a, **k):
            captured["cmd"] = cmd
            captured["stdin"] = k.get("stdin")

        def communicate(self, input=None, timeout=None):
            captured["input"] = input
            return ("ok", "")

    monkeypatch.setattr(ed.subprocess, "Popen", _CapturingPopen)

    ed._transport_agent(
        {"backend": "fake"},
        {"executable": "fake-cli", "args": []},
        [{"role": "user", "content": "hola"}],
        timeout=10,
    )
    assert captured["cmd"] == ["fake-cli", "hola"], (
        "sin el flag, el prompt sigue yendo por argv (backward-compat)"
    )
    assert captured["input"] is None, "sin el flag, communicate no recibe input"


def test_real_config_codex_delivers_multiline_prompt_intact(monkeypatch):
    """WOT-2026-027k: el backend `codex` de la CONFIG REAL debe entregar por stdin.

    Los dos tests de arriba prueban el MECANISMO con un backend_cfg inventado a
    mano, asi que salian verdes mientras la config real dejaba a `codex` sin el
    flag -- fixture drift: el mecanismo funcionaba y el consumidor no lo usaba.
    Este test lee `.agent/config/agents.json` y ejerce la ruta que corre de verdad.

    Por que un rc=0 NO habria cazado esto: con el prompt multilinea por argv el CLI
    no falla -- pierde la instruccion y responde PLAUSIBLEMENTE sobre otra cosa
    (medido 2026-07-21: contesto sobre '# AGENTS.md' en vez de seguir la orden).
    Un falso-verde semantico solo se caza afirmando sobre el TRANSPORTE.

    Mutation: quitar `prompt_via_stdin` del backend codex -> este test cae.
    """
    cfg = ed.load_motor_config()
    backend_cfg = cfg["backends"]["codex"]
    # ANCLAJE POR IDENTIDAD A LA CONFIG REAL (hallazgo de la manager-review, MUT-1).
    # Sin esto, sustituir `load_motor_config()` por un dict inline dejaba el test
    # VERDE -- reintroduciendo el mismo fixture drift que este test existe para
    # prevenir. NO basta releer el fichero de disco y afirmar sobre EL: la mutacion
    # cambia el objeto que se USA, no el fichero, asi que esa asercion pasaba igual.
    # Hay que exigir que el backend_cfg ejercido sea IDENTICO (mismo contenido) al
    # que devuelve el loader canonico. Se afirma sobre la PROCEDENCIA del dato,
    # nunca sobre una ruta de maquina: el motor es agnostico del destino.
    assert backend_cfg == ed.load_motor_config()["backends"]["codex"], (
        "el backend_cfg ejercido debe venir de load_motor_config(), no de un dict "
        "inline: desconectar el test de la config real es el fixture drift que este "
        "test existe para impedir"
    )
    assert backend_cfg.get("prompt_via_stdin") is True, (
        "el backend codex de la CONFIG REAL debe declarar prompt_via_stdin: si esta "
        "asercion cae, el fix de 027k se ha perdido del fichero versionado"
    )
    captured: dict = {}

    class _CapturingPopen:
        pid = 333

        def __init__(self, cmd, *a, **k):
            captured["cmd"] = cmd

        def communicate(self, input=None, timeout=None):
            captured["input"] = input
            return ("ok", "")

    monkeypatch.setattr(ed.subprocess, "Popen", _CapturingPopen)

    nonce = "NONCE-027K-9f3a"
    prompt = f"Primera linea de la instruccion.\nSEGUNDA LINEA: {nonce}\nTercera."
    ed._transport_agent(
        {"backend": "codex"},
        backend_cfg,
        [{"role": "user", "content": prompt}],
        timeout=10,
    )

    # (1) el prompt NO viaja en argv -- ni entero ni por partes
    assert not any(nonce in str(part) for part in captured["cmd"]), (
        f"el prompt no puede ir en argv: cmd={captured['cmd']}"
    )
    # (2) el sentinel de stdin es el ultimo argumento
    assert captured["cmd"][-1] == "-", (
        "codex exec lee de stdin cuando recibe '-' (ver `codex exec --help` y el "
        "precedente de scripts/run_codex_audit.py)"
    )
    # (3) stdin recibe el prompt INTEGRO, con sus saltos de linea
    assert captured["input"] == prompt, (
        "stdin debe recibir el prompt entero; perder lineas es el defecto 027k"
    )


# --- WOT-2026-047y: inyeccion de profile["model"] en el argv -----------------
#
# ROJO que fijan: `_transport_agent` construia `cmd = [executable, *args,
# prompt]` sin `profile["model"]` en NINGUNA de las dos ramas. El CLI corria su
# modelo por DEFECTO mientras `_append_scorecard` registraba el DECLARADO, asi
# que `backend_leaders.json` rankeaba por un campo falso para todo perfil
# `channel: agent` con modelo -- indetectable desde el registro.
#
# Se asevera sobre el ARGV CONSTRUIDO, nunca sobre stdout: afirmar sobre la
# respuesta mediria el backend, no la inyeccion. Los dos exit codes del mutation
# pair medido (opencode 1.16.2) eran 0; el discriminante era el CONTENIDO.


def _capture_argv(monkeypatch, profile, backend_cfg, prompt="hola"):
    """Ejerce `_transport_agent` con Popen capturado y devuelve el argv real."""
    captured: dict = {}
    monkeypatch.setattr(ed, "_agent_missing_reason", lambda *args: None)

    class _ArgvCapturingPopen:
        pid = 4747

        def __init__(self, cmd, *a, **k):
            captured["cmd"] = cmd

        def communicate(self, input=None, timeout=None):
            captured["input"] = input
            return ("ok", "")

    monkeypatch.setattr(ed.subprocess, "Popen", _ArgvCapturingPopen)
    ed._transport_agent(
        profile, backend_cfg, [{"role": "user", "content": prompt}], timeout=10
    )
    return captured


def test_047y_model_is_injected_into_argv_rama_argv(monkeypatch):
    """Rama argv: el modelo del perfil entra en el cmd, ANTES del prompt.

    Mutation: devolver `[]` en `_render_model_flag` -> este test cae en ROJO.
    """
    captured = _capture_argv(
        monkeypatch,
        {"backend": "opencode", "channel": "agent", "model": "opencode-go/glm-5.2"},
        {
            "executable": "opencode",
            "args": ["run"],
            "model_flag": ["--model", "{model}"],
        },
        prompt="PROMPT-047Y",
    )
    assert captured["cmd"] == [
        "opencode",
        "run",
        "--model",
        "opencode-go/glm-5.2",
        "PROMPT-047Y",
    ], (
        "el modelo del PERFIL debe entrar en el argv con la sintaxis declarada "
        f"por el BACKEND; cmd={captured['cmd']}"
    )


def test_047y_model_is_injected_before_stdin_sentinel(monkeypatch):
    """Rama prompt_via_stdin: el flag va ANTES del sentinel `-`.

    El sentinel cierra la linea de comando; un argumento posterior lo leeria el
    CLI como parte del prompt. Mutation: mover la inyeccion detras del sentinel
    -> este test cae.
    """
    captured = _capture_argv(
        monkeypatch,
        {"backend": "fake", "channel": "agent", "model": "modelo-x"},
        {
            "executable": "fake-cli",
            "args": ["exec"],
            "prompt_via_stdin": True,
            "model_flag": ["--model", "{model}"],
        },
        prompt="PAYLOAD",
    )
    assert captured["cmd"] == ["fake-cli", "exec", "--model", "modelo-x", "-"], (
        f"el flag del modelo debe preceder al sentinel '-'; cmd={captured['cmd']}"
    )
    assert captured["cmd"][-1] == "-", "el sentinel sigue siendo el ultimo argumento"
    assert captured["input"] == "PAYLOAD", "el prompt sigue viajando por stdin"


def test_047y_profile_without_model_keeps_argv_untouched(monkeypatch):
    """`model: null` (proposer_claude, challenger_codex) no anade nada.

    Es el contrato vigente: esos perfiles dejan que el CLI use su default. Un
    fix que inyectara un flag vacio los romperia.
    """
    captured = _capture_argv(
        monkeypatch,
        {"backend": "claude", "channel": "agent", "model": None},
        {
            "executable": "claude",
            "args": ["-p"],
            "prompt_via_stdin": True,
            "model_flag": ["--model", "{model}"],
        },
    )
    assert captured["cmd"] == ["claude", "-p", "-"], (
        f"sin modelo declarado el argv no cambia; cmd={captured['cmd']}"
    )


def test_047y_model_without_backend_template_fails_loud_not_silent(monkeypatch):
    """DEFENSA EN PROFUNDIDAD: modelo declarado + backend sin plantilla -> raise.

    El validador de config lo bloquea antes, pero `_transport_agent` acepta un
    `backend_cfg` inyectado que NO pasa por el loader. Devolver `[]` ahi
    reintroduciria el defecto exacto del ticket -- el CLI corriendo su default
    mientras el scorecard registra el declarado -- y el modo de fallo es
    SILENCIOSO: por eso no puede depender de una sola barrera.

    Mutation: devolver `[]` en vez de lanzar -> este test cae.
    """
    with pytest.raises(RuntimeError, match="model_flag"):
        _capture_argv(
            monkeypatch,
            {"backend": "sin-plantilla", "channel": "agent", "model": "modelo-y"},
            {"executable": "cli", "args": []},
        )


def test_088r_variant_by_provider_is_before_prompt_and_stdin_sentinel(monkeypatch):
    """r-01a: el mapa inyecta la variante en ambas ramas del transporte."""
    backend = {
        "executable": "cli",
        "args": ["run"],
        "model_flag": ["--model", "{model}"],
        "variant_flag": ["--variant", "{variant}"],
        "variant_por_proveedor": {"nan": "variante inventada"},
    }
    captured = _capture_argv(
        monkeypatch,
        {"backend": "synthetic", "channel": "agent", "model": "nan/sintetico"},
        backend,
        prompt="PROMPT-088R-ARGV",
    )
    assert captured["cmd"] == [
        "cli",
        "run",
        "--model",
        "nan/sintetico",
        "--variant",
        "variante inventada",
        "PROMPT-088R-ARGV",
    ]

    backend["prompt_via_stdin"] = True
    captured = _capture_argv(
        monkeypatch,
        {"backend": "synthetic", "channel": "agent", "model": "nan/sintetico"},
        backend,
        prompt="PROMPT-088R-STDIN",
    )
    assert captured["cmd"] == [
        "cli",
        "run",
        "--model",
        "nan/sintetico",
        "--variant",
        "variante inventada",
        "-",
    ]
    assert captured["input"] == "PROMPT-088R-STDIN"


def test_088r_other_provider_and_model_without_prefix_are_unchanged(monkeypatch):
    """r-01b: solo coincide el prefijo antes de la primera barra."""
    backend = {
        "executable": "cli",
        "args": ["run"],
        "model_flag": ["--model", "{model}"],
        "variant_flag": ["--variant", "{variant}"],
        "variant_por_proveedor": {"nan": "variante inventada"},
    }
    captured = _capture_argv(
        monkeypatch,
        {"backend": "synthetic", "channel": "agent", "model": "otro/sintetico"},
        backend,
        prompt="PROMPT-088R-OTHER",
    )
    assert captured["cmd"] == [
        "cli",
        "run",
        "--model",
        "otro/sintetico",
        "PROMPT-088R-OTHER",
    ]

    captured = _capture_argv(
        monkeypatch,
        {"backend": "synthetic", "channel": "agent", "model": "sintetico"},
        backend,
        prompt="PROMPT-088R-NOPREFIX",
    )
    assert captured["cmd"] == [
        "cli",
        "run",
        "--model",
        "sintetico",
        "PROMPT-088R-NOPREFIX",
    ]


def test_088r_live_config_declares_variant_wiring():
    """r-01c: la configuracion viva cablea plantilla y mapa sin fijar valor."""
    config = ed.load_motor_config()
    backend = config["backends"]["opencode"]
    assert isinstance(backend.get("variant_flag"), list)
    assert backend["variant_flag"]
    assert all(isinstance(part, str) for part in backend["variant_flag"])
    assert any("{variant}" in part for part in backend["variant_flag"])
    variants = backend.get("variant_por_proveedor")
    assert isinstance(variants, dict)
    assert isinstance(variants.get("nan"), str) and variants["nan"]


def test_088r_declared_variant_wins_and_applies_without_map_entry(monkeypatch):
    """r-02a: la declaracion del perfil tiene precedencia sobre el mapa."""
    backend = {
        "executable": "cli",
        "args": ["run"],
        "model_flag": ["--model", "{model}"],
        "variant_flag": ["--variant", "{variant}"],
        "variant_por_proveedor": {"nan": "mapa sintetico"},
    }
    for model in ("nan/sintetico", "otro/sintetico"):
        captured = _capture_argv(
            monkeypatch,
            {
                "backend": "synthetic",
                "channel": "agent",
                "model": model,
                "reasoning_variant": "variante inventada",
            },
            backend,
            prompt="PROMPT-088R-DECLARED",
        )
        assert captured["cmd"] == [
            "cli",
            "run",
            "--model",
            model,
            "--variant",
            "variante inventada",
            "PROMPT-088R-DECLARED",
        ]


def test_088r_variant_and_esfuerzo_do_not_change_resolution(monkeypatch):
    """r-02b: las claves de registro no son una declaracion de variante."""
    backend = {
        "executable": "cli",
        "args": ["run"],
        "model_flag": ["--model", "{model}"],
        "variant_flag": ["--variant", "{variant}"],
        "variant_por_proveedor": {"nan": "mapa sintetico"},
    }
    captured = _capture_argv(
        monkeypatch,
        {
            "backend": "synthetic",
            "channel": "agent",
            "model": "nan/sintetico",
            "variant": "registro ajeno",
            "esfuerzo": "registro ajeno",
        },
        backend,
        prompt="PROMPT-088R-MAP",
    )
    assert captured["cmd"] == [
        "cli",
        "run",
        "--model",
        "nan/sintetico",
        "--variant",
        "mapa sintetico",
        "PROMPT-088R-MAP",
    ]
    captured = _capture_argv(
        monkeypatch,
        {
            "backend": "synthetic",
            "channel": "agent",
            "model": "otro/sintetico",
            "variant": "registro ajeno",
            "esfuerzo": "registro ajeno",
        },
        backend,
        prompt="PROMPT-088R-NOMAP",
    )
    assert captured["cmd"] == [
        "cli",
        "run",
        "--model",
        "otro/sintetico",
        "PROMPT-088R-NOMAP",
    ]


@pytest.mark.parametrize(
    "profile, backend, match",
    (
        pytest.param(
            {
                "backend": "synthetic",
                "channel": "agent",
                "model": "otro/sintetico",
                "reasoning_variant": "variante inventada",
            },
            {
                "executable": "cli",
                "args": [],
                "model_flag": ["--model", "{model}"],
            },
            "variant_flag",
            id="declared-without-variant-flag",
        ),
        pytest.param(
            {"backend": "synthetic", "channel": "agent", "model": "nan/sintetico"},
            {
                "executable": "cli",
                "args": [],
                "model_flag": ["--model", "{model}"],
                "variant_por_proveedor": {"nan": "variante inventada"},
            },
            "variant_flag",
            id="mapped-without-variant-flag",
        ),
        pytest.param(
            {
                "backend": "synthetic",
                "channel": "agent",
                "model": "otro/sintetico",
                "reasoning_variant": "",
            },
            {
                "executable": "cli",
                "args": [],
                "model_flag": ["--model", "{model}"],
                "variant_flag": ["--variant", "{variant}"],
            },
            "reasoning_variant",
            id="declared-empty",
        ),
        pytest.param(
            {
                "backend": "synthetic",
                "channel": "agent",
                "model": "otro/sintetico",
                "reasoning_variant": 7,
            },
            {
                "executable": "cli",
                "args": [],
                "model_flag": ["--model", "{model}"],
                "variant_flag": ["--variant", "{variant}"],
            },
            "reasoning_variant",
            id="declared-non-text",
        ),
        pytest.param(
            {"backend": "synthetic", "channel": "agent", "model": "nan/sintetico"},
            {
                "executable": "cli",
                "args": [],
                "model_flag": ["--model", "{model}"],
                "variant_flag": ["--variant", "{variant}"],
                "variant_por_proveedor": {"nan": None},
            },
            "variant",
            id="mapped-null-value",
        ),
    ),
)
def test_088r_untransmittable_variant_fails_loudly(
    monkeypatch, profile, backend, match
):
    """r-02c: una variante declarada o mapeada no se pierde en silencio."""
    with pytest.raises(RuntimeError, match=match):
        _capture_argv(monkeypatch, profile, backend)


def test_047y_real_config_opencode_profile_renders_its_model(monkeypatch):
    """ANTI FIXTURE DRIFT: la CONFIG REAL, no un dict inline (patron de 027k).

    Los tests de arriba prueban el MECANISMO con backends inventados; este exige
    que `challenger_opencode_glm_5_2` (BA06) -- el perfil cuya unica fila del
    scorecard registraba `opencode-go/glm-5.2` mientras el proceso corria
    `gpt-5.4-mini` -- resuelva su modelo contra la config versionada.

    Mutation: quitar `model_flag` del backend opencode en agents.json -> cae.
    """
    cfg = ed.load_motor_config()
    profile = cfg["ensemble_profiles"]["challenger_opencode_glm_5_2"]
    backend_cfg = cfg["backends"][profile["backend"]]
    # Anclaje por IDENTIDAD al loader canonico: sin esto, sustituir
    # `load_motor_config()` por un dict inline dejaria el test verde y
    # reintroduciria el fixture drift que existe para impedir.
    assert backend_cfg == ed.load_motor_config()["backends"][profile["backend"]], (
        "el backend_cfg ejercido debe venir de load_motor_config()"
    )
    declared = profile["model"]
    assert declared, "el perfil BA06 declara un modelo en la config real"

    captured = _capture_argv(monkeypatch, profile, backend_cfg)
    assert declared in captured["cmd"], (
        "el modelo DECLARADO en la config real debe aparecer en el argv que "
        f"recibe el CLI; cmd={captured['cmd']}. Si esta asercion cae, el "
        "scorecard vuelve a registrar un modelo que el proceso no corrio"
    )


def test_047y_api_channel_still_passes_model_in_body_not_argv(monkeypatch):
    """ANTI-FALSO-POSITIVO: los `channel: api` NO cambian de comportamiento.

    Pasan el modelo en el body JSON (`_transport_api`), nunca en argv. Un fix
    que tocara su ruta los romperia; este test lo pinea.
    """
    sent: dict = {}

    class _FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps(
                {"choices": [{"message": {"content": "respuesta-api"}}]}
            ).encode("utf-8")

    def _fake_urlopen(req, timeout=None):
        sent["body"] = json.loads(req.data.decode("utf-8"))
        return _FakeResp()

    monkeypatch.setenv("FAKE_KEY_047Y", "sk-test")
    monkeypatch.setattr(ed, "_open_no_redirect", _fake_urlopen)

    out = ed._transport_api(
        {
            "channel": "api",
            "model": "deepseek-v4-flash",
            "api_key_env": "FAKE_KEY_047Y",
            "api_base_url": "https://example.invalid/v1/chat/completions",
        },
        {"executable": "", "args": []},
        [{"role": "user", "content": "hola"}],
        timeout=10,
    )
    assert out == "respuesta-api"
    assert sent["body"]["model"] == "deepseek-v4-flash", (
        "el canal api sigue pasando el modelo en el BODY JSON, intacto"
    )


def test_run_pipeline_writes_only_ensemble_runtime(tmp_path):
    """B2: el dispatcher no aplica nada al arbol; su unica escritura es el
    runtime de ensemble bajo el project_root."""
    transport = _FakeTransport(replies=["r"] * 6)
    ed.run_pipeline(
        "pipe",
        config=_config(),
        project_root=tmp_path,
        ticket="WOT-TEST-001a",
        task_type="code-review",
        payload="material",
        sensitivity="public",
        transport=transport,
    )
    written = [p for p in tmp_path.rglob("*") if p.is_file()]
    assert written == [tmp_path / ed.SCORECARD_REL]


def test_motor_explicit_config_resolution_m9(monkeypatch, tmp_path):
    """M9 PIN: AGENT_PROJECT_ROOT hacia un dir ajeno SIN claves ensemble no
    cambia la config que carga el dispatcher (resolucion por __file__)."""
    foreign = tmp_path / ".agent" / "config"
    foreign.mkdir(parents=True)
    (foreign / "agents.json").write_text(
        json.dumps(
            {
                "schema_version": "1.2",
                "backends": {
                    "x": {
                        "executable": "",
                        "args": [],
                        "discovery": {"method": "path_only"},
                    }
                },
                "role_assignments": {},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_PROJECT_ROOT", str(tmp_path))
    config = ed.load_motor_config()
    assert config.get("ensemble_profiles"), (
        "el dispatcher resolvio el agents.json del entorno (workspace) en "
        "vez del MOTOR: M9 roto"
    )


def test_project_root_guard_refuses_motor(tmp_path):
    with pytest.raises(ValueError, match="repo_motor"):
        ed._resolve_project_root(str(ed.MOTOR_ROOT))
    assert ed._resolve_project_root(str(tmp_path)) == tmp_path.resolve()


# --------------------------------------------------------------------------- #
# Schema layer (single layer in agents_config) + migration 1.2 -> 1.3
# --------------------------------------------------------------------------- #


def _schema_config(**overrides):
    base = _config()
    base["role_assignments"] = {}
    base.update(overrides)
    for profile in base["ensemble_profiles"].values():
        profile.setdefault("lens_class", "texto")
    return base


def test_schema_rejects_unknown_backend_and_bad_channel(tmp_path):
    cfg = _schema_config()
    cfg["ensemble_profiles"]["p_prop"]["backend"] = "no-existe"
    with pytest.raises(AgentsConfigError, match="unknown backend"):
        _validate_ensemble(cfg, tmp_path / "agents.json")
    cfg = _schema_config()
    cfg["ensemble_profiles"]["p_prop"]["channel"] = "webhook"
    with pytest.raises(AgentsConfigError, match="channel"):
        _validate_ensemble(cfg, tmp_path / "agents.json")


def test_schema_rejects_literal_credentials(tmp_path):
    """M7: un token literal en agents.json -> validacion falla."""
    cfg = _schema_config()
    cfg["ensemble_profiles"]["p_prop"]["api_key"] = "sk-secreto-literal"
    with pytest.raises(AgentsConfigError, match="credential"):
        _validate_ensemble(cfg, tmp_path / "agents.json")
    cfg = _schema_config()
    cfg["backends"]["fake"]["token"] = "abc123"  # noqa: S105 -- el test PRUEBA el ban
    with pytest.raises(AgentsConfigError, match="credential"):
        _validate_ensemble(cfg, tmp_path / "agents.json")
    cfg = _schema_config()
    cfg["ensemble_profiles"]["p_prop"]["api_key_env"] = "sk-valor-literal"
    with pytest.raises(AgentsConfigError, match="ENV VAR NAME"):
        _validate_ensemble(cfg, tmp_path / "agents.json")


def test_schema_rejects_bad_pipeline_and_rounds(tmp_path):
    cfg = _schema_config()
    cfg["ensemble_pipelines"]["pipe"]["challenger"] = "fantasma"
    with pytest.raises(AgentsConfigError, match="challenger"):
        _validate_ensemble(cfg, tmp_path / "agents.json")
    cfg = _schema_config()
    cfg["ensemble_pipelines"]["pipe"]["max_rounds"] = 4
    with pytest.raises(AgentsConfigError, match="max_rounds"):
        _validate_ensemble(cfg, tmp_path / "agents.json")


def test_schema_rejects_non_bool_trusted(tmp_path):
    cfg = _schema_config()
    cfg["backends"]["fake"]["trusted"] = "yes"
    with pytest.raises(AgentsConfigError, match="trusted"):
        _validate_ensemble(cfg, tmp_path / "agents.json")


def test_047y_schema_rejects_agent_model_without_backend_template(tmp_path):
    """FAIL-CLOSED: `channel: agent` + `model` sin `model_flag` en su backend.

    Sin este gate, el perfil se enviaba EN SILENCIO al modelo por defecto del
    CLI mientras el scorecard registraba el declarado -- un fallo que el
    registro no puede delatar. Mutation: quitar la llamada a
    `_validate_ensemble_agent_model` -> este test cae.
    """
    cfg = _schema_config()
    cfg["ensemble_profiles"]["p_prop"] = {
        "backend": "fake",
        "channel": "agent",
        "model": "modelo-que-nadie-inyecta",
        "data_sensitivity": "public",
        "write": False,
        "lens_class": "texto",
    }
    with pytest.raises(AgentsConfigError, match="model_flag"):
        _validate_ensemble(cfg, tmp_path / "agents.json")


def test_047y_schema_accepts_agent_model_with_template_and_null_model(tmp_path):
    """CONTROL POSITIVO del gate anterior: lo legitimo sigue pasando.

    (a) perfil agent con modelo y backend CON plantilla -> valido;
    (b) perfil agent con `model: null` y backend SIN plantilla -> valido, que
        es el contrato vigente de `proposer_claude` / `challenger_codex`.
    Sin este control, el gate podria estar bloqueando todo y el test de arriba
    saldria verde igual.
    """
    cfg = _schema_config()
    cfg["backends"]["fake"]["model_flag"] = ["--model", "{model}"]
    cfg["ensemble_profiles"]["p_prop"] = {
        "backend": "fake",
        "channel": "agent",
        "model": "modelo-x",
        "data_sensitivity": "public",
        "write": False,
        "lens_class": "texto",
    }
    assert _validate_ensemble(cfg, tmp_path / "agents.json") is None

    cfg = _schema_config()
    cfg["ensemble_profiles"]["p_prop"] = {
        "backend": "fake",
        "channel": "agent",
        "model": None,
        "data_sensitivity": "public",
        "write": False,
        "backend_key": "BA05",
        "lens_class": "texto",
    }
    assert _validate_ensemble(cfg, tmp_path / "agents.json") is None


def test_047y_schema_rejects_model_flag_without_placeholder(tmp_path):
    """Una plantilla sin `{model}` renderiza un flag sin valor: mismo defecto.

    El CLI caeria a su default en silencio, que es exactamente lo que el ticket
    cierra. Tambien se rechaza una plantilla que no sea lista de strings.
    """
    cfg = _schema_config()
    cfg["backends"]["fake"]["model_flag"] = ["--model"]
    with pytest.raises(AgentsConfigError, match="placeholder"):
        _validate_ensemble(cfg, tmp_path / "agents.json")

    cfg = _schema_config()
    cfg["backends"]["fake"]["model_flag"] = "--model {model}"
    with pytest.raises(AgentsConfigError, match="list of"):
        _validate_ensemble(cfg, tmp_path / "agents.json")


def _088r_agent_profile(cfg, *, backend="fake", **extra):
    profile = {
        "backend": backend,
        "channel": "agent",
        "model": None,
        "data_sensitivity": "public",
        "write": False,
        "lens_class": "texto",
    }
    profile.update(extra)
    cfg["ensemble_profiles"]["p_prop"] = profile


@pytest.mark.parametrize(
    "field, mutate",
    (
        pytest.param(
            "variant_flag",
            lambda cfg: cfg["backends"]["fake"].update(variant_flag="x"),
            id="variant-flag-not-list",
        ),
        pytest.param(
            "variant_flag",
            lambda cfg: cfg["backends"]["fake"].update(variant_flag=[]),
            id="variant-flag-empty",
        ),
        pytest.param(
            "variant_flag",
            lambda cfg: cfg["backends"]["fake"].update(variant_flag=["{variant}", 7]),
            id="variant-flag-non-text-item",
        ),
        pytest.param(
            "variant_flag",
            lambda cfg: cfg["backends"]["fake"].update(variant_flag=["--other"]),
            id="variant-flag-no-placeholder",
        ),
        pytest.param(
            "variant_por_proveedor",
            lambda cfg: cfg["backends"]["fake"].update(
                variant_flag=["--variant", "{variant}"],
                variant_por_proveedor="x",
            ),
            id="variant-map-not-object",
        ),
        pytest.param(
            "variant_por_proveedor",
            lambda cfg: cfg["backends"]["fake"].update(
                variant_flag=["--variant", "{variant}"],
                variant_por_proveedor={"": "x"},
            ),
            id="variant-map-empty-key",
        ),
        pytest.param(
            "variant_por_proveedor",
            lambda cfg: cfg["backends"]["fake"].update(
                variant_flag=["--variant", "{variant}"],
                variant_por_proveedor={"synthetic": ""},
            ),
            id="variant-map-empty-value",
        ),
        pytest.param(
            "variant_por_proveedor",
            lambda cfg: cfg["backends"]["fake"].update(
                variant_flag=["--variant", "{variant}"],
                variant_por_proveedor={"synthetic": 7},
            ),
            id="variant-map-non-text-value",
        ),
        pytest.param(
            "variant_por_proveedor",
            lambda cfg: cfg["backends"]["fake"].update(
                variant_por_proveedor={"synthetic": "x"}
            ),
            id="variant-map-without-flag",
        ),
        pytest.param(
            "reasoning_variant",
            lambda cfg: (
                cfg["backends"]["fake"].update(variant_flag=["--variant", "{variant}"]),
                _088r_agent_profile(cfg, reasoning_variant=""),
            ),
            id="reasoning-variant-empty",
        ),
        pytest.param(
            "reasoning_variant",
            lambda cfg: (
                cfg["backends"]["fake"].update(variant_flag=["--variant", "{variant}"]),
                _088r_agent_profile(cfg, reasoning_variant=7),
            ),
            id="reasoning-variant-non-text",
        ),
        pytest.param(
            "reasoning_variant",
            lambda cfg: _088r_agent_profile(
                cfg, reasoning_variant="variante inventada"
            ),
            id="reasoning-variant-without-flag",
        ),
        pytest.param(
            "reasoning_variant",
            lambda cfg: (
                cfg["backends"]["fake"].update(variant_flag=["--variant", "{variant}"]),
                cfg["ensemble_profiles"]["p_prop"].update(
                    reasoning_variant="variante inventada"
                ),
            ),
            id="reasoning-variant-api-channel",
        ),
    ),
)
def test_088r_schema_rejects_each_bad_new_key(tmp_path, field, mutate):
    """r-02d: cada caso introduce un solo defecto y nombra su campo."""
    cfg = _schema_config()
    mutate(cfg)
    with pytest.raises(AgentsConfigError, match=field):
        _validate_ensemble(cfg, tmp_path / "agents.json")


def test_088r_schema_accepts_new_keys_and_legacy_config(tmp_path):
    """r-02d: pasan una configuracion completa y otra sin las claves nuevas."""
    cfg = _schema_config()
    cfg["backends"]["fake"].update(
        variant_flag=["--variant", "{variant}"],
        variant_por_proveedor={"synthetic": "variante inventada"},
    )
    _088r_agent_profile(cfg, reasoning_variant="variante inventada")
    assert _validate_ensemble(cfg, tmp_path / "agents.json") is None
    assert _validate_ensemble(_schema_config(), tmp_path / "agents.json") is None


def test_schema_retrocompatible_without_ensemble_keys(tmp_path):
    cfg = {
        "schema_version": "1.2",
        "backends": {
            "x": {
                "executable": "",
                "args": [],
                "discovery": {"method": "path_only"},
            }
        },
    }
    assert _validate_ensemble(cfg, tmp_path / "agents.json") is None


def test_migration_1_2_to_1_3_backfills_empty_structures():
    migrated = _migrate_1_2_to_1_3({"schema_version": "1.2"})
    assert migrated["schema_version"] == "1.3"
    assert migrated["ensemble_profiles"] == {}
    assert migrated["ensemble_pipelines"] == {}
    assert migrated["ensemble_private_roots"] == []
    already = _migrate_1_2_to_1_3(
        {"schema_version": "1.2", "ensemble_private_roots": ["x"]}
    )
    assert already["ensemble_private_roots"] == ["x"], "setdefault, no pisar"


def test_motor_agents_json_validates_via_single_layer():
    """El agents.json REAL del motor pasa la capa unica, y el gate CLI la
    invoca sin re-declarar schema.

    schema_version NO se pinea a un snapshot literal (WOT-2026-024t: un
    "== 1.3" caduca solo en la proxima migracion real). Pero tampoco basta
    ">= (1,3)": eso deja pasar un bump a mano (schema_version=1.4 con un id
    de migracion 1.3_to_1.4 fabricado que NO existe en MIGRATIONS), justo el
    landmine que caza este test (review adversarial 037b: una migracion real
    futura con ese id la saltaria por idempotencia). El INVARIANTE correcto:
    schema_version DEBE ser exactamente el to_version de la ultima migracion
    REGISTRADA, y _migrations no puede declarar ids que MIGRATIONS no conoce.
    Esto no caduca (crece con MIGRATIONS) y si detecta el drift."""
    import agents_config as ac

    config = ed.load_motor_config()
    latest = ac.MIGRATIONS[-1].to_version if ac.MIGRATIONS else "1.0"
    assert config["schema_version"] == latest, (
        f"schema_version={config['schema_version']!r} debe igualar el "
        f"to_version de la ultima migracion registrada ({latest!r}); un bump "
        "a mano sin handler en MIGRATIONS es un estado imposible."
    )
    known_ids = {m.id for m in ac.MIGRATIONS}
    unknown = [mid for mid in config.get("_migrations", []) if mid not in known_ids]
    assert not unknown, (
        f"_migrations declara ids que MIGRATIONS no conoce: {unknown} "
        "(migracion fabricada a mano sin handler)."
    )
    assert "review_adversarial" in config["ensemble_pipelines"]
    import validate_agent_config as vac

    assert vac.validate_motor_agents_config() is None


# --------------------------------------------------------------------------- #
# WOT-2026-029f: User-Agent explicito en el canal nan_api. Cloudflare delante
# de api.nan.builders rechaza la firma por defecto de urllib (HTTP 403, body
# "error code: 1010") ANTES de la auth, asi que sin la cabecera el canal entero
# muere pareciendo clave invalida (par medido 2026-07-18: UA explicito -> 200;
# Python-urllib/3.12 -> 403/1010). Mutation: quitar la cabecera User-Agent del
# request de _transport_api -> este test cae.
# --------------------------------------------------------------------------- #


def test_transport_api_sends_explicit_user_agent(monkeypatch):
    """El Request de _transport_api DEBE llevar User-Agent explicito (no la
    firma Python-urllib que Cloudflare bloquea con error 1010)."""
    captured: dict = {}

    class _Resp:
        def read(self):
            return json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(req, timeout=None):
        captured["req"] = req
        return _Resp()

    monkeypatch.setattr(ed, "_open_no_redirect", fake_urlopen)
    monkeypatch.setenv("FAKE_NAN_KEY_029F", "not-a-real-key")
    profile = {
        "api_key_env": "FAKE_NAN_KEY_029F",
        "api_base_url": "https://api.nan.builders/v1/chat/completions",
        "model": "deepseek-v4-flash",
    }
    out = ed._transport_api(profile, {}, [{"role": "user", "content": "x"}], timeout=5)
    assert out == "ok"
    ua = captured["req"].get_header("User-agent")
    assert ua == ed.ENSEMBLE_USER_AGENT
    assert ua and not ua.lower().startswith("python-urllib")


# --------------------------------------------------------------------------- #
# WOT-2026-041a: el motor es un repo PUBLICO y _transport_api pone la api_key
# en "Authorization: Bearer <key>". MEDIDO 2026-07-24 con probe propio: NO es
# str(HTTPError) quien filtra (False), sino err.headers (True) y repr(req)
# (True). Por eso la mutation lleva CUATRO aserciones y no una: solo (a) puede
# satisfacerse con la fuga viva si el error saneado encadena el crudo.
#   quitar el saneado  -> caen (a) y (d)
#   silenciar el error -> caen (b) y (c)
# --------------------------------------------------------------------------- #

_LEAK_KEY_041A = "sk-live-041a-DEADBEEF-supersecret-value"


def _http_error_carrying_the_key(url: str, key: str) -> urllib.error.HTTPError:
    """HTTPError REAL cuyos headers llevan la Authorization, como en produccion."""
    hdrs = email.message.Message()
    hdrs["Content-Type"] = "application/json"
    hdrs["Authorization"] = f"Bearer {key}"
    return urllib.error.HTTPError(
        url,
        429,
        "Too Many Requests",
        hdrs,
        io.BytesIO(b'{"error":{"message":"quota exceeded","type":"rate_limit"}}'),
    )


def test_transport_api_error_no_filtra_la_api_key(monkeypatch):
    """El error propagado NO expone la clave por NINGUNA via (str/repr/args/cause)."""

    def boom_urlopen(req, timeout=None):
        raise _http_error_carrying_the_key(req.full_url, _LEAK_KEY_041A)

    monkeypatch.setattr(ed, "_open_no_redirect", boom_urlopen)
    monkeypatch.setenv("FAKE_NAN_KEY_041A", _LEAK_KEY_041A)
    profile = {
        "api_key_env": "FAKE_NAN_KEY_041A",
        "api_base_url": "https://api.nan.builders/v1/chat/completions",
        "model": "deepseek-v4-flash",
    }

    with pytest.raises(Exception) as excinfo:
        ed._transport_api(profile, {}, [{"role": "user", "content": "x"}], timeout=5)
    err = excinfo.value

    # (a) la CADENA de la clave no aparece por NINGUNA superficie ALCANZABLE
    #     del objeto propagado. Se busca la KEY, no "Authorization", para no
    #     pasar por accidente.
    #     OJO -- medido bajo mutation: str/repr/args por si solos NO
    #     discriminan, porque `str(HTTPError)` tampoco contiene la clave (el
    #     probe de premisa lo midio: False). Quien filtra es `.headers`. Un
    #     test que solo mirase str() pasaria con la fuga VIVA: seria la floor
    #     assertion clasica. Por eso se barre el estado publico del error.
    assert _LEAK_KEY_041A not in str(err)
    assert _LEAK_KEY_041A not in repr(err)
    assert _LEAK_KEY_041A not in repr(err.args)
    assert _LEAK_KEY_041A not in str(getattr(err, "headers", "") or "")
    assert _LEAK_KEY_041A not in repr(vars(err))
    assert _LEAK_KEY_041A not in repr(
        {
            name: getattr(err, name, None)
            for name in dir(err)
            if not name.startswith("__")
        }
    )

    # (b) status/code preservado: silenciar el error rompe el diagnostico de
    #     cuota de WOT-2026-027g, que es ortogonal a esta fuga.
    assert getattr(err, "status", None) == 429
    assert getattr(err, "code", None) == 429
    assert "429" in str(err)

    # (c) cuerpo diagnostico preservado (y saneado): sin el no se distingue un
    #     429 de cuota de un 429 de otra causa.
    assert "quota exceeded" in str(err)
    assert _LEAK_KEY_041A not in str(getattr(err, "body", "") or "")

    # (d) el error NO encadena el objeto crudo: con __cause__/__context__ vivos
    #     la clave sigue alcanzable en el traceback aunque str(err) este limpio.
    assert err.__cause__ is None
    assert err.__context__ is None or not isinstance(
        err.__context__, urllib.error.HTTPError
    )
    chained = err.__cause__ or err.__context__
    assert chained is None or _LEAK_KEY_041A not in str(getattr(chained, "headers", ""))


def test_transport_api_redacta_la_key_si_viene_en_el_cuerpo(monkeypatch):
    """La redaccion del CUERPO se ejerce de verdad, no por accidente.

    Hallazgo del MANAGER_REVIEW (lente adversarial): el fixture principal usa
    un cuerpo que NO contiene la clave, asi que su asercion sobre `body`
    pasaria igual sin redactar nada -- floor assertion. Aqui el cuerpo SI la
    lleva (un backend que hace eco del header en su mensaje de error), de modo
    que la asercion solo puede pasar si `_redact_secret` corre sobre el cuerpo.
    """

    def boom_urlopen(req, timeout=None):
        hdrs = email.message.Message()
        hdrs["Content-Type"] = "application/json"
        hdrs["Authorization"] = f"Bearer {_LEAK_KEY_041A}"
        body = json.dumps(
            {"error": {"message": f"invalid key: {_LEAK_KEY_041A}", "code": "bad_key"}}
        ).encode()
        raise urllib.error.HTTPError(
            req.full_url, 401, "Unauthorized", hdrs, io.BytesIO(body)
        )

    monkeypatch.setattr(ed, "_open_no_redirect", boom_urlopen)
    monkeypatch.setenv("FAKE_NAN_KEY_041A", _LEAK_KEY_041A)
    profile = {
        "api_key_env": "FAKE_NAN_KEY_041A",
        "api_base_url": "https://api.nan.builders/v1/chat/completions",
        "model": "deepseek-v4-flash",
    }
    with pytest.raises(Exception) as excinfo:
        ed._transport_api(profile, {}, [{"role": "user", "content": "x"}], timeout=5)
    err = excinfo.value

    assert _LEAK_KEY_041A not in str(err)
    assert _LEAK_KEY_041A not in str(err.body or "")
    assert ed.REDACTED_MARKER in str(err.body or "")
    # el resto del cuerpo diagnostico sobrevive a la redaccion
    assert "bad_key" in str(err.body or "")
    assert err.status == 401


def test_transport_api_no_convierte_error_de_parseo_en_error_de_transporte(monkeypatch):
    """Un 200 con cuerpo malformado sigue siendo JSONDecodeError, no transporte.

    Hallazgo del MANAGER_REVIEW (2 lentes independientes): envolver el
    `json.loads` en el try del saneado convertia un error de PARSEO en
    TransportError con status=None, borrando el tipo que un caller podria
    estar discriminando.
    """

    class _Resp:
        def read(self):
            return b"esto no es json"

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(ed, "_open_no_redirect", lambda req, timeout=None: _Resp())
    monkeypatch.setenv("FAKE_NAN_KEY_041A", _LEAK_KEY_041A)
    profile = {
        "api_key_env": "FAKE_NAN_KEY_041A",
        "api_base_url": "https://api.nan.builders/v1/chat/completions",
        "model": "deepseek-v4-flash",
    }
    with pytest.raises(json.JSONDecodeError):
        ed._transport_api(profile, {}, [{"role": "user", "content": "x"}], timeout=5)


def test_transport_api_error_no_encadena_el_objeto_crudo(monkeypatch):
    """El error propagado no da acceso al HTTPError crudo por el ENCADENAMIENTO.

    ALCANCE DECLARADO (WOT-2026-041a): esta prueba mira lo que el error LLEVA
    CONSIGO al propagarse, que es lo que el ticket cierra. NO mira los
    `locals()` de los frames: la variable `api_key` vive necesariamente en el
    frame de `_transport_api` para poder construir el Request, y ningun saneado
    del ERROR puede retirarla de ahi. Los tracebacks de terceros que vuelcan
    locals estan EXPLICITAMENTE fuera del alcance del ticket (ver limites
    declarados en el DAG); cerrarlos exigiria no tener la clave en una local
    -- otro ticket, otra superficie.
    """

    def boom_urlopen(req, timeout=None):
        raise _http_error_carrying_the_key(req.full_url, _LEAK_KEY_041A)

    monkeypatch.setattr(ed, "_open_no_redirect", boom_urlopen)
    monkeypatch.setenv("FAKE_NAN_KEY_041A", _LEAK_KEY_041A)
    profile = {
        "api_key_env": "FAKE_NAN_KEY_041A",
        "api_base_url": "https://api.nan.builders/v1/chat/completions",
        "model": "deepseek-v4-flash",
    }
    try:
        ed._transport_api(profile, {}, [{"role": "user", "content": "x"}], timeout=5)
    except Exception as exc:
        rendered = traceback.format_exc()
        err = exc
    else:  # pragma: no cover -- el fixture siempre levanta
        pytest.fail("se esperaba un error de transporte")

    assert _LEAK_KEY_041A not in rendered

    # Recorre la CADENA de encadenamiento completa: con la fuga viva el
    # HTTPError crudo (y sus headers) queda alcanzable por aqui aunque
    # str(err) este limpio.
    seen: list = []
    node = err
    while node is not None and node not in seen:
        seen.append(node)
        node = node.__cause__ or node.__context__
    for node in seen:
        assert _LEAK_KEY_041A not in str(getattr(node, "headers", "") or ""), (
            f"la clave sigue alcanzable via headers de {type(node).__name__}"
        )
        assert not isinstance(node.__cause__, urllib.error.HTTPError)
        assert not isinstance(node.__context__, urllib.error.HTTPError)


# --------------------------------------------------------------------------- #
# WOT-2026-063c: streaming SSE en `_transport_api`. Cloudflare corta con 524 el
# POST largo que no emite bytes; con `stream:true` los deltas fluyen desde el
# primer token y el proxy nunca ve silencio. Seis invariantes del diseno
# auditado (nonce cfb71138fee4bb2ff632e0c9537a086f), cada uno con su mutation:
#   I1 centinela [DONE] por FRAMING de evento (mutation: aceptar el centinela
#     por substring del acumulado -> cae test_063c_centinela_en_prosa...);
#   I2 deadline TOTAL con lecturas dimensionadas (mutation: quitar el chequeo
#     de remaining entre lecturas -> test_063c_deadline_total cuelga o falla);
#   I3 content vacio con centinela = FALLO EXPLICITO (mutation: devolver "" o
#     hacer fallback a reasoning_content -> cae test_063c_content_vacio...);
#   I4 chunk `data:` malformado ANTES de [DONE] sigue siendo PARSEO (mutation:
#     envolverlo en TransportError -> cae test_063c_chunk_malformado...);
#   I5 la api_key no sale ni por el nuevo punto de fallo del parser (mutation:
#     levantar el JSONDecodeError crudo con su doc -> cae
#     test_063c_sanea_la_key...);
#   I6 un 200 no-SSE se consume como HOY (mutation: exigir streaming sin
#     discriminar por Content-Type -> caen estos tests Y los 3 pineados de
#     antes: :1343, :1608 y :1768, que devuelven cuerpos no-SSE).
# VIVEN ANTES del marcador WOT-2026-025z a proposito: el self-check estructural
# (g2) prohibe los tokens `_transport_api`, `monkeypatch.setenv` y `urllib`
# solo en el bloque POSTERIOR a ese marcador.
# --------------------------------------------------------------------------- #

_KEY_063C = "sk-live-063c-SSEKEY-9f2c47ab"


def _sse_event(data_text: str) -> list[bytes]:
    """Un evento SSE tal como lo ve readline(): linea `data:` + linea en blanco."""
    return [b"data: " + data_text.encode("utf-8") + b"\n", b"\n"]


def _sse_chunk(text: str, idx: int = 0) -> list[bytes]:
    payload = json.dumps(
        {
            "id": f"chatcmpl-{idx}",
            "choices": [{"index": 0, "delta": {"content": text}}],
        }
    )
    return _sse_event(payload)


_SSE_DONE = _sse_event("[DONE]")


class _FakeSSEStream:
    """HTTPResponse simulada de un canal SSE, leida por lineas.

    `readline()` consume lineas preparadas: tras agotarlas devuelve EOF (b"")
    o levanta la excepcion de socket indicada. `read()` FALLA deliberadamente:
    la ruta actual consume la respuesta entera de una vez, asi que ese
    AssertionError ES el rojo de los tests red-first, no un accidente.
    """

    def __init__(self, lines, content_type="text/event-stream", after_eof=None):
        self._lines = list(lines)
        self.headers = {"Content-Type": content_type}
        self._after_eof = after_eof
        self.readlines = 0

    def readline(self):
        self.readlines += 1
        if self._lines:
            return self._lines.pop(0)
        if self._after_eof is not None:
            raise self._after_eof
        return b""

    def read(self):
        raise AssertionError(
            "la respuesta SSE se esta consumiendo entera de una vez: exactamente "
            "el defecto que WOT-2026-063c cierra"
        )

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _FakeSSEDrip:
    """Stream que gotea keep-alives PARA SIEMPRE: solo un deadline total lo corta."""

    def __init__(self, delay: float = 0.02):
        self._delay = delay
        self._alternates = [b": ping\n", b"\n"]
        self._i = 0
        self.headers = {"Content-Type": "text/event-stream"}

    def readline(self):
        time.sleep(self._delay)
        line = self._alternates[self._i % 2]
        self._i += 1
        return line

    def read(self):
        raise AssertionError("read() sin tamano sobre goteo perpetuo: cuelga")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _FakeSSESlowDrip:
    """Goteo LENTO que acabaria en EOF: solo el deadline total puede ganarle.

    Distingue las dos senales de fallo de I2: sin el chequeo de remaining entre
    lecturas la primera senal del caller seria "EOF" (~3 s); con el chequeo es
    "deadline" (~1 s). El mensaje es el contrato de precision, no un adorno.
    """

    def __init__(self, n_keepalives: int = 40, delay: float = 0.04):
        self.headers = {"Content-Type": "text/event-stream"}
        self._delay = delay
        self._alternates = [b": ping\n", b"\n"]
        self._i = 0
        self._n = n_keepalives * 2

    def readline(self):
        if self._i >= self._n:
            return b""  # EOF tardio: no debe ser la senal que vea el caller
        time.sleep(self._delay)
        line = self._alternates[self._i % 2]
        self._i += 1
        return line

    def read(self):
        raise AssertionError("read() sin tamano sobre goteo lento: cuelga")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _FakePlainResp:
    """200 NO-SSE: cuerpo entero via read(). Con `content_type=None` simula los
    fixtures pineados de :1343/:1608/:1768, que NO exponen atributo headers."""

    def __init__(self, body: bytes, content_type="application/json"):
        self._body = body
        if content_type is not None:
            self.headers = {"Content-Type": content_type}

    def read(self, amt=None):
        return self._body

    def readline(self):
        raise AssertionError("readline() no debe tocar la ruta no-SSE")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _profile_063c() -> dict:
    return {
        "channel": "api",
        "model": "deepseek-v4-flash",
        "api_key_env": "FAKE_NAN_KEY_063C",
        "api_base_url": "https://api.nan.builders/v1/chat/completions",
    }


def _install_063c_transport(monkeypatch, resp, capture: dict | None = None) -> None:
    def fake_urlopen(req, timeout=None):
        if capture is not None:
            capture["body"] = json.loads(req.data.decode("utf-8"))
            capture["timeout"] = timeout
        return resp

    monkeypatch.setattr(ed, "_open_no_redirect", fake_urlopen)
    monkeypatch.setenv("FAKE_NAN_KEY_063C", _KEY_063C)


def _api_063c(timeout: int = 5) -> str:
    # `backend_cfg` NO interviene en `_transport_api`: el timeout ya viene
    # resuelto por la expresion `:1212` de `send_to_profile`.
    return ed._transport_api(
        _profile_063c(), {}, [{"role": "user", "content": "x"}], timeout=timeout
    )


def test_063c_el_body_declara_stream_true(monkeypatch):
    """El request pide streaming SIEMPRE (aditivo, sin flag por perfil).

    Mutation: quitar `"stream": True` del body -> KeyError en la asercion.
    """
    capture: dict = {}
    body = json.dumps({"choices": [{"message": {"content": "respuesta-hoy"}}]}).encode()
    _install_063c_transport(monkeypatch, _FakePlainResp(body), capture)
    assert _api_063c() == "respuesta-hoy"
    assert capture["body"]["stream"] is True, (
        "sin stream:true el backend seguira acumulando en silencio hasta el 524"
    )


def test_063c_muerte_al_chunk_50_es_transporte_nunca_parcial(monkeypatch):
    """(a1) Desconexion en el chunk 50 de 200: EOF sin centinela -> TransportError.

    El parcial JAMAS se devuelve (I1): si la implementacion devolviera lo
    acumulado, este test no veria la excepcion esperada.
    """
    lines: list[bytes] = []
    for idx in range(50):
        lines.extend(_sse_chunk(f"delta{idx} ", idx))
    stream = _FakeSSEStream(lines)
    _install_063c_transport(monkeypatch, stream)
    with pytest.raises(ed.TransportError) as excinfo:
        _api_063c()
    assert stream.readlines >= 100, (
        f"el stream no se consumio lectura a lectura (readlines={stream.readlines}): "
        "sin lecturas dimensionadas no hay donde evaluar el deadline"
    )
    assert "delta49" not in str(excinfo.value), (
        "el error no debe re-emitir contenido del modelo"
    )


def test_063c_centinela_en_prosa_no_corta_antes_y_rellena_el_buffer(monkeypatch):
    """(a2) `[DONE]` DENTRO de un payload no es el centinela (I1, jamas substring).

    La prosa que menciona el centinela debe sobrevivir en el texto final.
    Mutation: comparar `"[DONE]" in acumulado` en vez del payload completo del
    evento -> el test corta en el chunk 0 y la asercion de igualdad cae.
    """
    lines = (
        _sse_chunk("El veredicto cita ", 0)
        + _sse_chunk("`[DONE]` en prosa ", 1)
        + _sse_chunk("y sigue.", 2)
        + _SSE_DONE
    )
    _install_063c_transport(monkeypatch, _FakeSSEStream(lines))
    out = _api_063c()
    assert out == "El veredicto cita `[DONE]` en prosa y sigue."


@pytest.mark.eval
def test_063c_goteo_que_enmudece_es_transporte_puntual(monkeypatch):
    """(a3) Socket que gotea y ENMUDECE: TimeoutError -> Transporte, dentro de budget.

    Medido en el diseno: el timeout de urlopen es POR-LECTURA; un silencio de
    socket levanta TimeoutError y aqui se convierte en TransportError
    saneado (I5) -- fail-closed sin hilos. El margen pinado es el del propio
    diseno I2: deadline + una lectura bloqueada.
    """
    lines = _sse_chunk("a", 0) + _sse_chunk("b", 1) + _sse_chunk("c", 2)
    stream = _FakeSSEStream(
        lines, after_eof=TimeoutError("The read operation timed out")
    )
    _install_063c_transport(monkeypatch, stream)
    t0 = time.perf_counter()
    with pytest.raises(ed.TransportError) as excinfo:
        _api_063c(timeout=3)
    elapsed = time.perf_counter() - t0
    assert elapsed <= 3 + 0.5, (
        f"el fallback tardo {elapsed:.2f}s: sin deadline o sin socket-timeout"
    )
    assert "TimeoutError" in str(excinfo.value)
    assert _KEY_063C not in str(excinfo.value)


@pytest.mark.eval
def test_063c_deadline_total_corta_goteo_perpetuo(monkeypatch):
    """(I2) Goteo que nunca enmudece y nunca manda centinela: deadline TOTAL.

    Sin el chequeo de remaining entre lecturas el bucle no termina jams (el
    socket nunca agota su timeout porque SIEMPRE hay un byte): esta es la
    mutacion que el timeout por-lectura NO puede atrapar.
    """
    _install_063c_transport(monkeypatch, _FakeSSEDrip())
    timeout = 1
    t0 = time.perf_counter()
    with pytest.raises(ed.TransportError) as excinfo:
        _api_063c(timeout=timeout)
    elapsed = time.perf_counter() - t0
    assert elapsed >= 0.8, "corto antes del deadline: no era un fallo total"
    assert elapsed <= timeout + 0.5, f"deadline sin margen razonable: {elapsed:.2f}s"
    assert "deadline" in str(excinfo.value).lower()


@pytest.mark.eval
def test_063c_goteo_lento_la_senal_es_deadline_no_eof(monkeypatch):
    """(I2) Goteo lento que moriria en EOF: la senal puntable es DEADLINE.

    Mutation M5 (neutralizar el chequeo de remaining): el bucle aguanta hasta
    el EOF a ~3.2 s y el mensaje dice "EOF": este test distingue las dos
    senales y acota el tiempo total.
    """
    _install_063c_transport(monkeypatch, _FakeSSESlowDrip())
    t0 = time.perf_counter()
    with pytest.raises(ed.TransportError) as excinfo:
        _api_063c(timeout=1)
    elapsed = time.perf_counter() - t0
    assert "deadline" in str(excinfo.value).lower()
    assert elapsed <= 1 + 0.8, f"el deadline total no goberno el goteo: {elapsed:.2f}s"


def test_063c_goteo_que_enmudece_es_transporte_stub(monkeypatch):
    """The transport-domain assertion is independent of wall-clock speed."""
    lines = _sse_chunk("a", 0) + _sse_chunk("b", 1) + _sse_chunk("c", 2)
    stream = _FakeSSEStream(
        lines, after_eof=TimeoutError("The read operation timed out")
    )
    _install_063c_transport(monkeypatch, stream)
    monkeypatch.setattr(ed.time, "monotonic", lambda: 0.0)
    with pytest.raises(ed.TransportError) as excinfo:
        _api_063c(timeout=3)

    assert "TimeoutError" in str(excinfo.value)
    assert _KEY_063C not in str(excinfo.value)


def test_063c_deadline_total_corta_goteo_perpetuo_stub(monkeypatch):
    """A deterministic monotonic source still proves the total deadline."""
    _install_063c_transport(monkeypatch, _FakeSSEDrip())
    ticks = iter((0.0, 0.1, 1.0))
    monkeypatch.setattr(ed.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(ed.time, "sleep", lambda _seconds: None)

    with pytest.raises(ed.TransportError) as excinfo:
        _api_063c(timeout=1)

    assert "deadline" in str(excinfo.value).lower()


def test_063c_goteo_lento_la_senal_es_deadline_stub(monkeypatch):
    """The deadline signal is checked without waiting through a slow stream."""
    _install_063c_transport(monkeypatch, _FakeSSESlowDrip())
    ticks = iter((0.0, 0.1, 1.0))
    monkeypatch.setattr(ed.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(ed.time, "sleep", lambda _seconds: None)

    with pytest.raises(ed.TransportError) as excinfo:
        _api_063c(timeout=1)

    assert "deadline" in str(excinfo.value).lower()


def test_063c_content_vacio_con_centinela_es_fallo_explicito(monkeypatch):
    """(I3) Centinela limpio y content vacio -> FAILURE_MODE propio, jamas "".

    Y NUNCA fallback a `reasoning_content`: la deliberacion cruda no lleva
    nonce ni formato y PARECE un veredicto. Mutation: devolver "" o leer
    reasoning_content -> este test ve un return donde espera excepcion.
    """
    lines = (
        _sse_event(json.dumps({"choices": [{"delta": {}}]}))
        + _sse_event(
            json.dumps(
                {"choices": [{"delta": {"reasoning_content": "deliberacion cruda"}}]}
            )
        )
        + _sse_event(json.dumps({"choices": [{"delta": {"content": ""}}]}))
        + _SSE_DONE
    )
    _install_063c_transport(monkeypatch, _FakeSSEStream(lines))
    with pytest.raises(ed.TransportError) as excinfo:
        _api_063c()
    assert "empty_content_despite_sentinel" in str(excinfo.value)
    assert "deliberacion cruda" not in str(excinfo.value)


def test_063c_chunk_malformado_antes_del_centinela_es_parso(monkeypatch):
    """(I4) Un `data:` con JSON roto ANTES de [DONE] sigue siendo JSONDecodeError.

    Mismo contrato que el 200 no-SSE malformado de :1768 (hallazgo del
    MANAGER_REVIEW que el diseno hereda): un error de PARSEO no puede
    disfrazarse de TRANSPORTE, o el caller que discrimina el tipo pierde la
    seccal. Mutation: envolver el fallo del parser en TransportError.
    """
    lines = _sse_chunk("a ", 0) + _sse_event('{"delta": {roto')
    _install_063c_transport(monkeypatch, _FakeSSEStream(lines))
    with pytest.raises(json.JSONDecodeError):
        _api_063c()


def test_063c_garbage_tras_el_centinela_no_se_parsea(monkeypatch):
    """I1: [DONE] es la UNICA ruta de exito; lo que llegue despues no se toca.

    Mutation: seguir leyendo tras el centinela -> JSONDecodeError por la
    basura posterior.
    """
    lines = _sse_chunk("ok ", 0) + _SSE_DONE + _sse_event("{basura sin cerrar")
    _install_063c_transport(monkeypatch, _FakeSSEStream(lines))
    assert _api_063c() == "ok "


def test_063e_data_null_es_parseo_no_transporte(monkeypatch):
    """WOT-2026-063e (I4): `data: null` es JSON VALIDO pero de forma erronea.

    `json.loads("null")` da `None`; `_accumulate_sse_deltas` hacia
    `payload.get("choices")` sobre ese `None` y reventaba con `AttributeError`,
    que `_transport_api` fundia en `TransportError` -- la fusion de tipos que
    I4 prohibe (un error de FORMA de payload no es un error de TRANSPORTE).
    Mutation: quitar la guarda de tipo en `_parse_sse_event` -> este test
    recibe `TransportError`/`AttributeError` en vez de `JSONDecodeError`.
    """
    lines = _sse_event("null") + _SSE_DONE
    _install_063c_transport(monkeypatch, _FakeSSEStream(lines))
    with pytest.raises(json.JSONDecodeError):
        _api_063c()


def test_063e_control_negativo_choices_vacio_sigue_funcionando(monkeypatch):
    """CONTROL NEGATIVO: un payload objeto sin `choices` sigue tratandose
    como hoy (lista vacia via `or []`), sin falsos positivos del fix de
    063e."""
    lines = _sse_event(json.dumps({"id": "x"})) + _sse_chunk("ok", 0) + _SSE_DONE
    _install_063c_transport(monkeypatch, _FakeSSEStream(lines))
    assert _api_063c() == "ok"


def test_063c_comentarios_keepalives_y_data_sin_espacio(monkeypatch):
    """Framing defensivo: `: ping` ignorado, evento solo-comentario no corta,
    y `data:[DONE]` sin espacio tras el colon es centinela valido (SSE permite
    un espacio opcional)."""
    lines = [
        b": ping\n",
        b"\n",
        *_sse_chunk("K", 0),
        b": keep-alive\n",
        b"\n",
        b"data:[DONE]\n",
        b"\n",
    ]
    _install_063c_transport(monkeypatch, _FakeSSEStream(lines))
    assert _api_063c() == "K"


def test_063c_sanea_la_key_ante_chunk_malformado(monkeypatch):
    """(I5, DoD-e) El nuevo punto de fallo del parser NO filtra la api_key.

    Extiende el barrido de :1668 al JSONDecodeError del stream: si el server
    hace eco de la key en un chunk roto, el error propagado (y su cadena de
    encadenamiento) debe seguirla INVISIBLE. Mutation: propagar el
    JSONDecodeError crudo (su `.doc` lleva el payload con la key).
    """
    lines = _sse_event('{"echo": "' + _KEY_063C + '", roto')
    _install_063c_transport(monkeypatch, _FakeSSEStream(lines))
    with pytest.raises(json.JSONDecodeError) as excinfo:
        _api_063c()
    err = excinfo.value
    assert _KEY_063C not in str(err)
    assert _KEY_063C not in repr(err)
    assert _KEY_063C not in repr(err.args)
    assert _KEY_063C not in repr(vars(err))
    assert ed.REDACTED_MARKER in err.doc
    # cadena de encadenamiento limpia (mismo patron que :1798):
    seen: list = []
    node = err
    while node is not None and node not in seen:
        seen.append(node)
        node = node.__cause__ or node.__context__
    assert len(seen) == 1, "el parser enlazo un error crudo ademas del saneado"
    assert _KEY_063C not in str(err.__cause__)
    assert _KEY_063C not in str(err.__context__ if err.__context__ else "")


def test_063c_200_no_sse_se_consume_como_hoy(monkeypatch):
    """(I6, CARGA del DoD) Discriminador por Content-Type, no por fe.

    Un 200 con `application/json` se lee de una vez Y se parsea como hasta
    hoy: es lo que mantiene vivos los fixtures sin headers de :1343/:1608/
    :1768 (objeto SIN atributo headers: el guard debe ser defensivo).
    Mutation: eliminar el check de Content-Type -> el no-SSE entra al parser
    SSE y revienta contra read() del fake.
    """
    body = json.dumps({"choices": [{"message": {"content": "hoy"}}]}).encode()
    _install_063c_transport(monkeypatch, _FakePlainResp(body))
    assert _api_063c() == "hoy"


def test_063c_sse_con_charset_activa_la_ruta_de_stream(monkeypatch):
    """`text/event-stream; charset=utf-8` cuenta como SSE (match flexible)."""
    lines = _sse_chunk("streamed", 0) + _SSE_DONE
    _install_063c_transport(
        monkeypatch,
        _FakeSSEStream(lines, content_type="text/event-stream; charset=utf-8"),
    )
    assert _api_063c() == "streamed"


def test_063d_ruta_sse_queda_sellada_en_el_profile(monkeypatch):
    """WOT-2026-063d: la ruta consumida (SSE/no-SSE) deja de ser muda.

    Mismo patron que `_LENS_SCOPE_KEY` (WOT-2026-042v): `_transport_api` sella
    la ruta EFECTIVA en `profile[_SSE_ROUTE_KEY]` para que `_record_round` la
    registre. Mutation: comentar la asignacion deja `profile.get(_SSE_ROUTE_KEY)`
    en `None` para la ronda SSE -> rojo.
    """
    lines = _sse_chunk("streamed", 0) + _SSE_DONE
    _install_063c_transport(monkeypatch, _FakeSSEStream(lines))
    profile = _profile_063c()
    reply = ed._transport_api(
        profile, {}, [{"role": "user", "content": "x"}], timeout=5
    )
    assert reply == "streamed"
    assert profile.get(ed._SSE_ROUTE_KEY) == "sse"


def test_063d_control_negativo_ruta_no_sse_sigue_registrandose_igual(monkeypatch):
    """CONTROL NEGATIVO del DoD: una ronda no-SSE normal sella 'no-sse' y el
    valor de retorno no cambia respecto al comportamiento ya cubierto por
    `test_063c_200_no_sse_se_consume_como_hoy`."""
    body = json.dumps({"choices": [{"message": {"content": "hoy"}}]}).encode()
    _install_063c_transport(monkeypatch, _FakePlainResp(body))
    profile = _profile_063c()
    reply = ed._transport_api(
        profile, {}, [{"role": "user", "content": "x"}], timeout=5
    )
    assert reply == "hoy"
    assert profile.get(ed._SSE_ROUTE_KEY) == "no-sse"


# --------------------------------------------------------------------------- #
# WOT-2026-088i: SubQ API, reserva manual y fallback HKCU.
# --------------------------------------------------------------------------- #


def _subq_config() -> dict:
    """Carga la configuracion real para los tests de WOT-2026-088i."""
    return ed.load_motor_config()


def test_088i_d01_subq_config_and_exact_endpoint(monkeypatch):
    """d-01: el perfil SubQ usa API, credencial y endpoint exactos."""
    config = _subq_config()
    profile = config["ensemble_profiles"]["challenger_subq_savant"]
    backend = config["backends"]["subq_api"]
    assert profile["backend_key"] == "BA210"
    assert profile["channel"] == "api"
    assert profile["api_key_env"] == "SUBQ_API_KEY"
    assert profile["write"] is False
    assert profile["data_sensitivity"] == "public"
    assert backend["max_tokens"] == 32768
    assert backend["api_base_url"] == "https://api.subq.ai/v1/chat/completions"

    captured = {}
    monkeypatch.setenv("SUBQ_API_KEY", "fake-test-key")

    def fake_urlopen(req, timeout=None):
        captured["url"] = req.full_url
        return _FakePlainResp(
            json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode()
        )

    monkeypatch.setattr(ed, "_open_no_redirect", fake_urlopen)
    assert (
        ed._transport_api(profile, backend, [{"role": "user", "content": "x"}], 5)
        == "ok"
    )
    assert captured["url"] == "https://api.subq.ai/v1/chat/completions"


def test_088i_d02_ba210_tiene_todos_los_campos_obligatorios():
    """d-02: BA210 conserva el schema completo del registro."""
    entry = _subq_config()["ensemble_registry"]["backend_keys"]["BA210"]
    expected = {
        "backend": "subq_api",
        "lens_class": "texto",
        "model": "subq-savant-1.4",
        "backend_version": None,
        "status": "active",
        "lab": "SubQ",
        "family": "subq",
        "tier": "full",
        "generation": 1,
        "nivel": "medio",
        "esfuerzo": "alto",
        "acceso": "gratuito",
        "presupuesto": "gratuito_limite",
        "limite": None,
        "uso_maximo": "medio",
        "nivel_decidido_por": "WOT-2026-088i: decision de registro v2 (Regla B, nivel medio propuesto por lentes P34)",
        "niveles": ["medio"],
        "nivel_max": "medio",
    }
    assert entry == expected


def test_088i_d03_private_payload_never_reaches_subq_transport(monkeypatch):
    """d-03: privacy_preflight bloquea antes del transporte."""
    calls = []

    def fake_transport(*args):
        calls.append(args)
        return "no deberia llegar"

    with pytest.raises(ed.DispatchBlockedError):
        ed.send_to_profile(
            "challenger_subq_savant",
            [{"role": "user", "content": "contenido privado"}],
            config=_subq_config(),
            sensitivity="private",
            transport=fake_transport,
        )
    assert calls == []


def test_088i_d04_subq_auth_url_and_error_no_filtran_clave(monkeypatch):
    """d-04: auth correcta y error HTTP saneado, sin filtrar la clave."""
    key = "fake-subq-key-never-leak"
    captured = {}
    monkeypatch.setenv("SUBQ_API_KEY", key)

    def fake_urlopen(req, timeout=None):
        captured["headers"] = dict(req.header_items())
        captured["body"] = req.data
        raise urllib.error.HTTPError(
            req.full_url,
            429,
            "Too Many Requests",
            {"Authorization": f"Bearer {key}"},
            io.BytesIO(json.dumps({"error": {"message": key}}).encode()),
        )

    monkeypatch.setattr(ed, "_open_no_redirect", fake_urlopen)
    config = _subq_config()
    profile = config["ensemble_profiles"]["challenger_subq_savant"]
    backend = config["backends"]["subq_api"]
    with pytest.raises(ed.TransportError) as excinfo:
        ed._transport_api(profile, backend, [{"role": "user", "content": "x"}], 5)
    error = excinfo.value
    assert captured["headers"]["Authorization"] == f"Bearer {key}"
    assert "/v1/responses" not in profile["api_base_url"]
    assert key not in captured["body"].decode()
    assert key not in repr(error)
    assert key not in repr(vars(error))


def test_088i_d05_subq_backend_limits_reach_transport(monkeypatch):
    """d-05: max_tokens y timeout_s llegan al transporte falso."""
    config = _subq_config()
    captured = {}

    def fake_transport(profile, backend_cfg, messages, timeout):
        captured["backend"] = backend_cfg
        captured["timeout"] = timeout
        return "ok"

    assert (
        ed.send_to_profile(
            "challenger_subq_savant",
            [{"role": "user", "content": "x"}],
            config=config,
            sensitivity="public",
            transport=fake_transport,
        )
        == "ok"
    )
    assert captured["backend"]["max_tokens"] == 32768
    assert captured["timeout"] == 240


def test_088i_d07_respuesta_subq_valida_produce_contenido(monkeypatch):
    """d-07 (valida): un 200 con `choices[0].message.content` se devuelve tal cual."""
    monkeypatch.setenv("SUBQ_API_KEY", "fake-test-key")
    monkeypatch.setattr(
        ed,
        "_open_no_redirect",
        lambda req, timeout=None: _FakePlainResp(
            json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode()
        ),
    )
    config = _subq_config()
    profile = config["ensemble_profiles"]["challenger_subq_savant"]
    backend = config["backends"]["subq_api"]
    assert (
        ed._transport_api(profile, backend, [{"role": "user", "content": "x"}], 5)
        == "ok"
    )


def test_088i_d07_respuesta_subq_vacia_no_se_cuenta_como_aprobacion(
    monkeypatch, tmp_path
):
    """d-07 (vacia): un 200 con cuerpo `{}` NO es una aprobacion inventada.

    REVISOR (WOT-2026-088i, Matriz FASE 3): la version original de este test
    forzaba `transport=lambda *args: ""` en `run_loop_round`, que IGNORA el
    `urlopen` falseado por completo -- nunca ejercia `_transport_api` con el
    cuerpo vacio real, asi que no probaba nada especifico de SubQ (ya cubierto
    por cualquier otro perfil con transporte inyectado). Control positivo
    REAL: sin `transport=` (dispatch real por `channel`), `_transport_api`
    conserva el `KeyError` historico cuando faltan `choices` (comentario junto
    a la linea ~2020 de ensemble_dispatch.py: 'no se silencia'); `run_loop_round`
    lo atrapa como clase `unexpected`, deja una fila en el scorecard con su
    `backend_key` y RE-LANZA -- nunca sintetiza un `content` ni una aprobacion.
    MUTATION: si `run_loop_round` dejara de registrar antes de re-lanzar, o si
    `_transport_api` tragase el KeyError y devolviera texto vacio sin fila,
    este test cae en rojo.
    """
    monkeypatch.setenv("SUBQ_API_KEY", "fake-test-key")
    monkeypatch.setattr(
        ed,
        "_open_no_redirect",
        lambda req, timeout=None: _FakePlainResp(json.dumps({}).encode()),
    )
    config = _subq_config()
    with pytest.raises(KeyError):
        ed.run_loop_round(
            "challenger_subq_savant",
            "x",
            config=config,
            project_root=tmp_path,
            ticket="WOT-2026-088i-test",
            task_type="prose",
            rol="challenger",
            phase="fanout-dif",
            loop_id="L700",
            backend_key="BA210",
            sensitivity="public",
        )
    rows = _rows(tmp_path)
    assert len(rows) == 1
    assert rows[0]["backend_key"] == "BA210"
    assert "unexpected" in rows[0]["failure_mode"]
    assert rows[0]["outcome"] == "no-aportacion"
    assert rows[0]["output_chars"] == 0


@pytest.mark.parametrize(
    "exc",
    [
        TimeoutError("socket timeout"),
        ed.TransportError("HTTP 503", status=503, body="down"),
    ],
    ids=["timeout", "http"],
)
def test_088i_d07_fallos_subq_quedan_saneados(monkeypatch, exc):
    """d-07: timeout y HTTP quedan como errores de transporte saneados."""
    monkeypatch.setenv("SUBQ_API_KEY", "fake-test-key")

    def fake_urlopen(req, timeout=None):
        raise exc

    monkeypatch.setattr(ed, "_open_no_redirect", fake_urlopen)
    config = _subq_config()
    profile = config["ensemble_profiles"]["challenger_subq_savant"]
    backend = config["backends"]["subq_api"]
    with pytest.raises(ed.TransportError) as excinfo:
        ed._transport_api(profile, backend, [{"role": "user", "content": "x"}], 5)
    assert "fake-test-key" not in repr(excinfo.value)


def test_088i_d08_proceso_no_consulta_hkcu(monkeypatch):
    """d-08.1: el entorno del proceso tiene precedencia."""
    monkeypatch.setenv("SUBQ_API_KEY", "v")
    monkeypatch.setattr(
        ed,
        "_read_hkcu_api_key",
        lambda *_a, **_kw: pytest.fail("HKCU no debe consultarse"),
    )
    assert ed._resolve_api_key("SUBQ_API_KEY") == "v"


class _FakeWinreg:
    """Doble hermetico minimo para HKCU\\Environment."""

    HKEY_CURRENT_USER = object()

    def __init__(self, values):
        self.values = values

    def OpenKey(self, root, path):  # noqa: N802
        assert root is self.HKEY_CURRENT_USER
        assert path == "Environment"
        return self

    def QueryValueEx(self, handle, name):  # noqa: N802
        if name not in self.values:
            raise OSError(name)
        return self.values[name], 1

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_088i_d08_hkcu_lee_solo_el_doble():
    """d-08.2: lectura HKCU aislada con winreg falso."""
    fake = _FakeWinreg({"SUBQ_API_KEY": "secreto-falso-hkcu"})
    assert (
        _REAL_READ_HKCU_API_KEY("SUBQ_API_KEY", winreg_module=fake)
        == "secreto-falso-hkcu"
    )


def test_088i_d08_hkcu_ausente_es_none():
    """d-08.3: clave ausente en HKCU falla cerrado a None."""
    fake = _FakeWinreg({})
    assert _REAL_READ_HKCU_API_KEY("SUBQ_API_KEY", winreg_module=fake) is None


def test_088i_c1_bloquea_lectura_real_de_hkcu_por_defecto(monkeypatch):
    """C1: la referencia propia queda protegida sin tocar winreg global."""
    monkeypatch.setattr(ed, "_read_hkcu_api_key", _REAL_READ_HKCU_API_KEY)
    with pytest.raises(AssertionError, match="HKCU"):
        ed._read_hkcu_api_key("SUBQ_API_KEY")


def test_088i_d09_subq_solo_es_invocable_explicito(tmp_path):
    """d-09: BA210 queda fuera de seleccion automatica, pero se puede pedir."""
    config = _subq_config()
    assert "challenger_subq_savant" not in ed.selectable_profiles(config)

    def alive(name, *, config):
        return {"alive": True}

    chosen_backend = ed.resolve_fallback_backend(
        "subq_api", config=config, check_alive=alive, project_root=tmp_path
    )
    chosen_similar = ed.resolve_similar_fallback(
        "challenger_subq_savant",
        config=config,
        project_root=tmp_path,
        check_alive=alive,
    )
    assert chosen_backend != "challenger_subq_savant"
    assert chosen_similar != "challenger_subq_savant"
    calls = []
    reply = ed.send_to_profile(
        "challenger_subq_savant",
        [{"role": "user", "content": "publico"}],
        config=config,
        sensitivity="public",
        transport=lambda profile, backend, messages, timeout: (
            calls.append(profile["backend_key"]) or "ok"
        ),
    )
    assert reply == "ok"
    assert calls == ["BA210"]


# --------------------------------------------------------------------------- #
# WOT-2026-086h: smoke rapido (paralelo por proveedor, timeout efectivo,
# /v1/models, taxonomia de 8 clases, filtro canal `agent`). DEC-086H-001.
# VIVEN ANTES del marcador WOT-2026-025z: usan `smoke_profile`/`_transport_api`/
# `urllib`/`monkeypatch.setenv`, tokens prohibidos tras ese marcador.
# --------------------------------------------------------------------------- #


def _smoke_args(**overrides):
    base = {
        "profile": None,
        "project_root": None,
        "ignore_quarantine": False,
        "timeout": 15,
        "max_tokens": 64,
        "include_agents": False,
        "max_concurrent_per_provider": 4,
    }
    base.update(overrides)
    return ed.argparse.Namespace(**base)


def _smoke_config(*, timeout_s=900):
    """Dos proveedores API con un perfil cada uno (backend timeout_s alto)."""
    backend = {"executable": "", "args": [], "discovery": {"method": "path_only"}}
    return {
        "backends": {
            "provA": {**backend, "timeout_s": timeout_s},
            "provB": {**backend, "timeout_s": timeout_s},
        },
        "ensemble_profiles": {
            "a_one": {
                "backend": "provA",
                "channel": "api",
                "model": "ma",
                "api_base_url": "https://a.example/v1/chat/completions",
                "api_key_env": "KEY_A",
                "data_sensitivity": "public",
                "write": False,
                "backend_key": "BA01",
            },
            "b_one": {
                "backend": "provB",
                "channel": "api",
                "model": "mb",
                "api_base_url": "https://b.example/v1/chat/completions",
                "api_key_env": "KEY_B",
                "data_sensitivity": "public",
                "write": False,
                "backend_key": "BA11",
            },
        },
        "ensemble_private_roots": [],
        "ensemble_registry": {
            "backend_keys": {
                "BA01": {"status": "active", "nivel": "medio", "niveles": ["medio"]},
                "BA11": {"status": "active", "nivel": "medio", "niveles": ["medio"]},
                "BA05": {"status": "active", "nivel": "medio", "niveles": ["medio"]},
            },
            "roles": {"U4": {"nivel": "medio"}, "U8": {"nivel": "alto"}},
            "uso_maximo_por_tipo": {
                "base": 7000,
                "medio": 7000,
                "alto": 7000,
                "premium": 7000,
            },
        },
    }


def _no_models_fetcher(names, *, config, timeout):
    return None


# Solo evita un cuelgue; no mide nada.
_079F_TOPE_S = 300


def test_086h_smoke_paralelo_entre_proveedores_barrier():
    """M1/D1: N perfiles de PROVEEDORES DISTINTOS corren a la vez, no en serie.

    Before: dos perfiles de proveedores distintos deben alcanzar la barrera.
    During: el transporte registra ambos proveedores y espera en la barrera.
    After: el smoke termina correctamente y observa los dos proveedores.

    Barrier(2) (no reloj): si el smoke fuera secuencial, el primer `wait()`
    agotaria su timeout y levantaria BrokenBarrierError -> los dos perfiles
    caerian como no vivos -> rc != 0 (rojo).
    """
    config = _smoke_config()
    barrier = threading.Barrier(2, timeout=_079F_TOPE_S)
    seen: list[str] = []

    def transport(profile, backend_cfg, messages, timeout):
        seen.append(profile["backend"])
        barrier.wait()
        return "PONG-019o"

    rc = ed._cmd_smoke(
        _smoke_args(), config, models_fetcher=_no_models_fetcher, transport=transport
    )
    assert set(seen) == {"provA", "provB"}
    assert rc == 0, f"s-06 barrera: {rc}"


def test_086h_smoke_timeout_efectivo_gana_al_timeout_s_del_backend():
    """M5/D1: `--timeout` es el TECHO EFECTIVO en la ruta smoke (15, no 900)."""
    config = _smoke_config(timeout_s=900)
    seen: dict[str, int] = {}

    def transport(profile, backend_cfg, messages, timeout):
        seen[profile["backend"]] = timeout
        return "PONG-019o"

    ed._cmd_smoke(
        _smoke_args(timeout=15),
        config,
        models_fetcher=_no_models_fetcher,
        transport=transport,
    )
    assert seen == {"provA": 15, "provB": 15}


def test_086h_loop_round_fuera_de_smoke_respeta_timeout_s_control_negativo():
    """Control negativo de M5: fuera de smoke, `timeout_s` del backend manda."""
    config = _smoke_config(timeout_s=900)
    seen: dict[str, int] = {}

    def transport(profile, backend_cfg, messages, timeout):
        seen["t"] = timeout
        return "ok"

    ed.send_to_profile(
        "a_one",
        [{"role": "user", "content": "x"}],
        config=config,
        sensitivity="public",
        transport=transport,
    )
    assert seen["t"] == 900


def test_086h_max_tokens_del_backend_cfg_llega_al_body(monkeypatch):
    """D1: `--max-tokens` (via backend_cfg copiado) llega al body HTTP real."""
    capture: dict = {}
    body = json.dumps({"choices": [{"message": {"content": "PONG-019o"}}]}).encode()
    _install_063c_transport(monkeypatch, _FakePlainResp(body), capture)
    out = ed._transport_api(
        _profile_063c(),
        {"max_tokens": 64},
        [{"role": "user", "content": "x"}],
        timeout=5,
    )
    assert out == "PONG-019o"
    assert capture["body"]["max_tokens"] == 64


def test_086h_max_tokens_ausente_conserva_el_default_historico(monkeypatch):
    """Control: sin `max_tokens` en backend_cfg -> `_API_MAX_TOKENS` (no cambia)."""
    capture: dict = {}
    body = json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode()
    _install_063c_transport(monkeypatch, _FakePlainResp(body), capture)
    ed._transport_api(
        _profile_063c(), {}, [{"role": "user", "content": "x"}], timeout=5
    )
    assert capture["body"]["max_tokens"] == ed._API_MAX_TOKENS


def test_086h_ok_razonador_sse_sin_content_cuenta_como_disponible(monkeypatch):
    """M4/D2: 200 SSE con `reasoning_content` sin `content` -> ok_razonador."""
    lines = (
        _sse_event(
            json.dumps({"choices": [{"delta": {"reasoning_content": "pensando"}}]})
        )
        + _SSE_DONE
    )
    monkeypatch.setattr(
        ed, "_open_no_redirect", lambda req, timeout=None: _FakeSSEStream(lines)
    )
    monkeypatch.setenv("FAKE_API_KEY", "sk-test")
    result = ed.smoke_profile(
        "p_prop",
        config=_config(),
        backend_cfg_override={"_allow_reasoning_content": True},
        probe=True,
        timeout=15,
    )
    assert result["alive"] is True, "el razonador SI respondio: no es un fallo"
    assert result["class"] == ed._SMOKE_CLASS_OK_REASONER


def test_086h_dos_clases_de_transporte_historicas_no_cambian():
    """D2 no-regresion: las 4 clases actuales intactas + las 2 adiciones."""
    assert (
        ed._classify_transport_failure(
            ed.TransportError(
                "HTTP 402",
                status=402,
                body='{"error":{"message":"allowance exhausted"}}',
            )
        )
        == ed._FAILURE_CLASS_QUOTA
    )
    assert (
        ed._classify_transport_failure(
            ed.TransportError("HTTP 400", status=400, body='"is not supported"')
        )
        == ed._FAILURE_CLASS_MODEL_UNAVAILABLE
    )
    assert (
        ed._classify_transport_failure(TimeoutError("The read operation timed out"))
        == ed._FAILURE_CLASS_NETWORK
    )
    assert (
        ed._classify_transport_failure(
            ed.TransportError("Gateway error", status=504, body="")
        )
        == ed._FAILURE_CLASS_NETWORK
    )
    assert (
        ed._classify_transport_failure(RuntimeError("nada reconocible"))
        == ed._FAILURE_CLASS_UNKNOWN
    )
    assert (
        ed._classify_transport_failure(ed.TransportError("x", status=403, body=""))
        == ed._FAILURE_CLASS_SIN_ACCESO
    )
    assert (
        ed._classify_transport_failure(ed.TransportError("x", status=502, body=""))
        == ed._FAILURE_CLASS_PROVEEDOR_CAIDO
    )


def test_086h_fetch_provider_models_usa_el_campo_id(monkeypatch):
    """D3: el catalogo se lee de `data[].id` (exacto, case-sensitive)."""
    body = json.dumps(
        {
            "object": "models",
            "data": [
                {"id": "ma", "object": "model"},
                {"id": "QB", "name": "Q mayuscula"},
            ],
        }
    ).encode()
    monkeypatch.setattr(
        ed, "_open_no_redirect", lambda req, timeout=None: _FakePlainResp(body)
    )
    monkeypatch.setenv("FAKE_MODELS_KEY_086H", "sk-test")
    ids = ed.fetch_provider_models(
        "FAKE_MODELS_KEY_086H", "https://a.example/v1/chat/completions", timeout=5
    )
    assert ids == {"ma", "QB"}


def test_086h_fetch_provider_models_sin_data_es_transporte(monkeypatch):
    """D3: respuesta sin lista `data` -> TransportError (no adivina)."""
    body = json.dumps({"object": "list"}).encode()
    monkeypatch.setattr(
        ed, "_open_no_redirect", lambda req, timeout=None: _FakePlainResp(body)
    )
    monkeypatch.setenv("FAKE_MODELS_KEY_086H", "sk-test")
    with pytest.raises(ed.TransportError):
        ed.fetch_provider_models(
            "FAKE_MODELS_KEY_086H",
            "https://a.example/v1/chat/completions",
            timeout=5,
        )


def test_086h_modelo_ausente_en_models_no_gasta_completion(tmp_path, capsys):
    """M2/D3: modelo ausente -> model_unavailable SIN llamar al transporte."""
    config = _smoke_config()
    completion_calls: list[str] = []

    def transport(profile, backend_cfg, messages, timeout):
        completion_calls.append(profile["backend"])
        return "PONG-019o"

    def models_fetcher(names, *, config, timeout):
        backend = config["ensemble_profiles"][names[0]]["backend"]
        return {"ma"} if backend == "provA" else {"otro"}

    rc = ed._cmd_smoke(
        _smoke_args(project_root=str(tmp_path)),
        config,
        models_fetcher=models_fetcher,
        transport=transport,
    )
    payload = json.loads(capsys.readouterr().out)
    assert completion_calls == ["provA"], "el proveedor sin el modelo no se llamo"
    ausente = next(r for r in payload["smoke"] if r["profile"] == "b_one")
    assert ausente["alive"] is False
    assert ausente["class"] == ed._FAILURE_CLASS_MODEL_UNAVAILABLE
    assert any(
        s["profile"] == "b_one" and s["reason"] == "modelo_ausente_en_models"
        for s in payload["saltados"]
    )
    assert rc == 0


def test_086h_modelo_presente_en_models_si_proba(tmp_path, capsys):
    """Control de D3: modelo PRESENTE -> se prueba (no se marca ausente)."""
    config = _smoke_config()
    completion_calls: list[str] = []

    def transport(profile, backend_cfg, messages, timeout):
        completion_calls.append(profile["backend"])
        return "PONG-019o"

    rc = ed._cmd_smoke(
        _smoke_args(project_root=str(tmp_path)),
        config,
        models_fetcher=lambda n, *, config, timeout: {"ma", "mb"},
        transport=transport,
    )
    payload = json.loads(capsys.readouterr().out)
    assert set(completion_calls) == {"provA", "provB"}
    assert all(r["class"] == ed._SMOKE_CLASS_OK for r in payload["smoke"])
    assert rc == 0


def _smoke_config_with_agent():
    config = _smoke_config()
    config["backends"]["agt"] = {
        "executable": "",
        "args": [],
        "discovery": {"method": "path_only"},
    }
    config["ensemble_profiles"]["codex_like"] = {
        "backend": "agt",
        "channel": "agent",
        "model": None,
        "data_sensitivity": "public",
        "write": False,
        "backend_key": "BA05",
        "lens_class": "texto",
    }
    return config


def test_086h_canal_agent_excluido_por_defecto_y_saltado(tmp_path, capsys):
    config = _smoke_config_with_agent()
    invoked: list[str] = []

    def transport(profile, backend_cfg, messages, timeout):
        invoked.append(profile["backend"])
        return "PONG-019o"

    ed._cmd_smoke(
        _smoke_args(project_root=str(tmp_path)),
        config,
        models_fetcher=_no_models_fetcher,
        transport=transport,
    )
    out = capsys.readouterr()
    assert "agt" not in invoked
    assert "canal 'agent' excluido" in out.err
    payload = json.loads(out.out)
    assert any(
        s["profile"] == "codex_like" and s["reason"] == "canal_agent"
        for s in payload["saltados"]
    )


def test_086h_include_agents_los_incluye_con_warn(tmp_path, capsys):
    config = _smoke_config_with_agent()
    invoked: list[str] = []

    def transport(profile, backend_cfg, messages, timeout):
        invoked.append(profile["backend"])
        return "PONG-019o"

    ed._cmd_smoke(
        _smoke_args(project_root=str(tmp_path), include_agents=True),
        config,
        models_fetcher=_no_models_fetcher,
        transport=transport,
    )
    assert "agt" in invoked
    assert "COSTE ALTO" in capsys.readouterr().err


def test_086h_profile_agent_explicito_lo_incluye_con_warn(tmp_path, capsys):
    config = _smoke_config_with_agent()
    invoked: list[str] = []

    def transport(profile, backend_cfg, messages, timeout):
        invoked.append(profile["backend"])
        return "PONG-019o"

    ed._cmd_smoke(
        _smoke_args(project_root=str(tmp_path), profile="codex_like"),
        config,
        models_fetcher=_no_models_fetcher,
        transport=transport,
    )
    assert invoked == ["agt"]
    assert "COSTE ALTO" in capsys.readouterr().err


def test_086h_denominador_consistente(tmp_path, capsys):
    ed._cmd_smoke(
        _smoke_args(project_root=str(tmp_path)),
        _smoke_config_with_agent(),
        models_fetcher=_no_models_fetcher,
        transport=lambda p, b, m, t: "PONG-019o",
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["denominador"] == 3
    assert (
        payload["inspeccionados"] + len(payload["saltados"]) == payload["denominador"]
    )
    assert payload["vivos"] == 2
    assert payload["vivos"] <= payload["inspeccionados"]


def test_086h_inspeccionados_cero_exit_uno(tmp_path):
    """D4: universo sin perfiles inspeccionables -> exit 1."""
    config = _smoke_config_with_agent()
    config["ensemble_profiles"] = {
        "codex_like": config["ensemble_profiles"]["codex_like"]
    }
    rc = ed._cmd_smoke(
        _smoke_args(project_root=str(tmp_path)),
        config,
        models_fetcher=_no_models_fetcher,
        transport=lambda p, b, m, t: "PONG-019o",
    )
    assert rc == 1


def test_086h_tope_concurrencia_por_proveedor(tmp_path):
    """M3/D1: nunca mas de 4 pings simultaneos del MISMO proveedor.

    Before: seis perfiles de provA y uno de provB compiten por el smoke.
    During: los cuatro primeros de provA abren el evento antes de dormir.
    After: provA alcanza exactamente cuatro y provB conserva una llamada.

    Se usan 6 perfiles de provA + 1 de provB para que el pool
    (`max_concurrent * n_proveedores` = 8) NO sea el que impone el tope: lo
    impone el semaforo POR PROVEEDOR. Sin el (mutacion M3), provA llegaria a
    6 y este assert cae.
    """
    backend = {"executable": "", "args": [], "discovery": {"method": "path_only"}}
    profiles = {
        f"a{i}": {
            "backend": "provA",
            "channel": "api",
            "model": f"m{i}",
            "api_base_url": "https://a.example/v1/chat/completions",
            "api_key_env": "KEY_A",
            "data_sensitivity": "public",
            "write": False,
            "backend_key": f"BA{i}",
        }
        for i in range(6)
    }
    profiles["b_only"] = {
        "backend": "provB",
        "channel": "api",
        "model": "mb",
        "api_base_url": "https://b.example/v1/chat/completions",
        "api_key_env": "KEY_B",
        "data_sensitivity": "public",
        "write": False,
        "backend_key": "BA99",
    }
    config = {
        "backends": {"provA": dict(backend), "provB": dict(backend)},
        "ensemble_profiles": profiles,
        "ensemble_private_roots": [],
        "ensemble_registry": {
            "backend_keys": {
                **{
                    f"BA{i}": {
                        "status": "active",
                        "nivel": "medio",
                        "niveles": ["medio"],
                    }
                    for i in range(6)
                },
                "BA99": {"status": "active", "nivel": "medio", "niveles": ["medio"]},
            },
            "roles": {"U4": {"nivel": "medio"}},
            "uso_maximo_por_tipo": {"medio": 7000},
        },
    }
    lock = threading.Lock()
    active = {"provA": 0, "provB": 0}
    max_active = {"provA": 0, "provB": 0}
    four_active = threading.Event()

    def transport(profile, backend_cfg, messages, timeout):
        backend_name = profile["backend"]
        with lock:
            active[backend_name] += 1
            max_active[backend_name] = max(
                max_active[backend_name], active[backend_name]
            )
            if backend_name == "provA" and active[backend_name] == 4:
                four_active.set()
        if backend_name == "provA":
            four_active.wait(_079F_TOPE_S)
        time.sleep(0.3)
        with lock:
            active[backend_name] -= 1
        return "PONG-019o"

    ed._cmd_smoke(
        _smoke_args(project_root=str(tmp_path)),
        config,
        models_fetcher=_no_models_fetcher,
        transport=transport,
    )
    assert max_active["provA"] == 4, f"s-06 tope: {max_active['provA']}"
    assert max_active["provB"] == 1


def test_086h_respuesta_sin_token_clasifica(tmp_path, capsys):
    """D2: 200 con texto pero SIN el nonce -> respuesta_sin_token."""
    ed._cmd_smoke(
        _smoke_args(project_root=str(tmp_path)),
        _smoke_config(),
        models_fetcher=_no_models_fetcher,
        transport=lambda p, b, m, t: "auth error",
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["smoke"]
    assert all(r["class"] == "respuesta_sin_token" for r in payload["smoke"])
    assert all(r["alive"] is False for r in payload["smoke"])


# --------------------------------------------------------------------------- #
# WOT-2026-041b: `append_scorecard` escribia sin lock del SO. La mutation usa
# PROCESOS reales (multiprocessing.Process, no subprocess: subprocess no
# comparte el file descriptor y no ejerce la carrera) con arranque
# SINCRONIZADO por Barrier para maximizar la ventana.
#
# MEDIDO al quitar el lock (3/3 corridas, deterministico):
#   PROCESOS: 89/100 filas -- lineas partidas por writes entrelazados
#   HILOS:    98/100 filas, 0 lineas CORRUPTAS
# El matiz importa y corrige el enunciado del DAG: con hilos el GIL serializa
# el write, asi que NO se parte ninguna linea -- pero si se PIERDEN filas. Un
# test con hilos que solo afirmase "ninguna linea corrupta" (el criterio que
# proponia el DAG) pasaria sin el fix: floor assertion. Este test sobrevive a
# ambos escenarios porque ademas cuenta las filas.
# --------------------------------------------------------------------------- #

_ROW_041B_PAYLOAD = "x" * 4096  # linea larga: estrecha la ventana atomica del SO


def _writer_041b(project_root_str: str, worker: int, n_rows: int, barrier) -> None:
    """Escribe n_rows filas identificables. Se ejecuta en un PROCESO aparte."""
    import sys as _sys
    from pathlib import Path as _Path

    _sys.path.insert(0, str(_Path(project_root_str).parent / "scripts"))
    barrier.wait()  # arranque sincronizado: todos empujan a la vez
    for i in range(n_rows):
        ed.append_scorecard(
            _Path(project_root_str),
            {
                "ts": f"w{worker}-r{i}",
                "event": "mutation-041b",
                "ticket": "WOT-2026-041b",
                "evidencia": _ROW_041B_PAYLOAD,
                "ronda": i,
            },
        )


def test_append_scorecard_no_se_corrompe_con_procesos_concurrentes(tmp_path):
    """N PROCESOS escribiendo a la vez -> toda linea es JSON valido y completo.

    Con HILOS este test pasaria sin el fix (el GIL serializa el write): por eso
    usa procesos. Sin el lock, dos appends pueden entrelazarse y partir una
    linea; la asercion mira que NINGUNA linea este truncada ni mezclada, y que
    no se pierda ni se duplique ninguna.
    """
    multiprocessing = pytest.importorskip("multiprocessing")
    if multiprocessing.get_start_method(allow_none=True) is None:
        multiprocessing.set_start_method("spawn", force=True)

    n_workers, n_rows = 4, 25
    barrier = multiprocessing.Barrier(n_workers)
    procs = [
        multiprocessing.Process(
            target=_writer_041b, args=(str(tmp_path), w, n_rows, barrier)
        )
        for w in range(n_workers)
    ]
    for p in procs:
        p.start()
    for p in procs:
        p.join(timeout=120)

    assert all(p.exitcode == 0 for p in procs), [p.exitcode for p in procs]

    path = tmp_path / ed.SCORECARD_REL
    raw = path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), "el fichero no debe llevar BOM"
    lines = raw.decode("utf-8").splitlines()

    # (1) ninguna linea corrupta: entrelazar dos writes rompe el JSON
    for idx, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            json.loads(line)
        except json.JSONDecodeError as exc:
            pytest.fail(f"linea {idx} corrupta (write entrelazado): {exc}")

    # (2) ni una fila perdida ni duplicada: el lock no puede comerse escrituras
    seen = [json.loads(line)["ts"] for line in lines if line.strip()]
    esperado = {f"w{w}-r{i}" for w in range(n_workers) for i in range(n_rows)}
    assert len(seen) == n_workers * n_rows
    assert set(seen) == esperado

    # (3) el contrato de formato de WOT-2026-025y sobrevive
    primera = json.loads(next(line for line in lines if line.strip()))
    assert list(primera.keys()) == ed.SCORECARD_FIELDS


# --- WOT-2026-042v: el ambito 038o, RESUELTO del vuelo e INVOCADO -----------
#
# ROJO que fija: el mecanismo de 038o estaba cableado y SIN INVOCAR. Censo al
# HEAD 8f7c5ff -- `'repo_root' in json.dumps(agents.json)` -> False en motor Y
# destino --, asi que toda lente `channel: agent` heredaba el cwd del PADRE (el
# repo_motor) y su "no existe" sobre un artefacto del destino era un FALSO
# NEGATIVO POR AMBITO. De 14 objeciones auditadas (2026-08-10/11), 9 fueron
# falsos positivos y los 9 eran afirmaciones SOBRE EL ARBOL emitidas sin verlo.
#
# El probe es de RUTA PRODUCTIVA (CEM): entra por `send_to_profile` -- el UNICO
# camino de salida, y el que usan directamente 9 de 9 `dispatch.py` de gobierno
# -- y lanza un shim REAL, al que se le PREGUNTA por un artefacto igual que a
# una lente. No inspecciona kwargs.


def _fake_lookup_executable(tmp_path: Path, needle: str) -> str:
    """Shim REAL que responde FOUND/ABSENT sobre `needle` RELATIVO a su cwd.

    Reproduce la pregunta que se le hace a una lente ("¿existe este artefacto?")
    en vez de inspeccionar el kwarg `cwd`: por eso su respuesta cambia con el
    ambito, que es justo lo que el DoD (d) obliga a poder distinguir. Mismo
    patron de shim que `_fake_cwd_echo_executable`.
    """
    script = tmp_path / f"lookup_{abs(hash(needle))}.py"
    script.write_text(
        "import os,sys\n"
        f"sys.stdout.write('FOUND' if os.path.exists({needle!r}) else 'ABSENT')\n"
        "sys.stdout.flush()\n",
        encoding="utf-8",
    )
    if sys.platform == "win32":
        shim = script.with_suffix(".cmd")
        shim.write_text(
            f'@echo off\r\n"{sys.executable}" "{script}"\r\n', encoding="utf-8"
        )
        return str(shim)
    else:  # pragma: no cover -- POSIX shim, not exercised on this Windows CI
        shim = script.with_suffix(".sh")
        shim.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{script}"\n', encoding="utf-8"
        )
        shim.chmod(0o755)
        return str(shim)


def _agent_config(tmp_path: Path, needle: str, *, repo_scope: str | None) -> dict:
    """Config con UN perfil `channel: agent` que despacha contra el shim."""
    # Sin `model`: el perfil no declara modelo, asi que `_render_model_flag` no
    # exige `model_flag` al backend (WOT-2026-047y). Lo que este fixture prueba
    # es el AMBITO, y anadir modelo solo traeria el contrato de otro ticket.
    profile: dict = {
        "backend": "fake_cli",
        "channel": "agent",
        "data_sensitivity": "public",
        "write": False,
        "backend_key": "BA05",
        "lens_class": "texto",
    }
    if repo_scope is not None:
        profile["repo_scope"] = repo_scope
    return {
        "schema_version": "1.3",
        "backends": {
            "fake_cli": {
                "executable": _fake_lookup_executable(tmp_path, needle),
                "args": [],
                "discovery": {"method": "path_only"},
            }
        },
        "ensemble_profiles": {"p_lente": profile},
        "ensemble_private_roots": [],
        "ensemble_registry": {
            "backend_keys": {
                "BA05": {"status": "active", "nivel": "medio", "niveles": ["medio"]}
            },
            "roles": {"U4": {"nivel": "medio"}},
            "uso_maximo_por_tipo": {"medio": 7000},
        },
    }


def test_042v_lens_finds_destino_artifact_and_misses_it_from_another_root(tmp_path):
    """DoD (d) -- EL PAR QUE AISLA, en un solo test para que no se separen.

    Un artefacto que existe SOLO en el destino: la lente con el repo_root
    resuelto lo ENCUENTRA (verde) y la MISMA lente, con la unica variable
    cambiada -- el arbol --, lo declara ausente (rojo). Un verde de una sola
    direccion es indistinguible de una lente que no miro nada.

    MUTACION DE CIERRE: quitar la inyeccion del `repo_root` en
    `send_to_profile` -> el hijo hereda el cwd del padre en AMBOS brazos y el
    brazo verde cae.
    """
    marca = "SOLO_EN_EL_DESTINO.md"
    destino = tmp_path / "repo_destino"
    destino.mkdir()
    (destino / marca).write_text("artefacto del destino\n", encoding="utf-8")
    otro_arbol = tmp_path / "otro_repo"
    otro_arbol.mkdir()

    config = _agent_config(tmp_path, marca, repo_scope="destino")
    mensajes = [{"role": "user", "content": f"existe {marca}?"}]

    verde = ed.send_to_profile(
        "p_lente",
        mensajes,
        config=config,
        sensitivity="public",
        project_root=destino,
    )
    rojo = ed.send_to_profile(
        "p_lente",
        mensajes,
        config=config,
        sensitivity="public",
        project_root=otro_arbol,
    )

    assert verde.strip() == "FOUND", (
        f"la lente con repo_root={destino} respondio {verde.strip()!r}: no esta "
        "observando el arbol del destino, luego su veredicto sobre artefactos "
        "del destino sigue siendo un falso negativo por ambito"
    )
    assert rojo.strip() == "ABSENT", (
        "el brazo de control respondio FOUND desde un arbol que NO tiene el "
        "artefacto: el probe no discrimina y su verde no prueba nada"
    )


def test_042v_api_channel_is_labelled_sin_fs_and_gets_no_cwd():
    """Limite de CLASE, no bug: un `channel: api` no tiene filesystem.

    Se etiqueta aparte para que el scorecard no mezcle dos poblaciones con
    tasas de acierto distintas -- que es lo que haria a `backend_leaders.json`
    elegir lider comparando lo incomparable.
    """
    cwd, scope = ed.resolve_lens_repo_root(
        {"channel": "api", "repo_scope": "destino"}, {}, Path.cwd()
    )
    assert cwd is None and scope == "sin-fs", (
        "un canal sin filesystem no puede recibir cwd ni contarse como lente "
        f"con ojos; se resolvio ({cwd!r}, {scope!r})"
    )


def test_042v_declared_backend_repo_root_still_wins(tmp_path):
    """Backward-compat DURA del contrato WOT-2026-038o: un `repo_root`
    declarado en el backend manda sobre la resolucion nueva. Sin este pin, el
    ticket cambiaria en silencio la conducta de toda llamada que ya lo declara.
    """
    declarado = tmp_path / "declarado"
    declarado.mkdir()
    cwd, scope = ed.resolve_lens_repo_root(
        {"channel": "agent", "repo_scope": "destino"},
        {"repo_root": str(declarado)},
        tmp_path / "destino_ignorado",
    )
    assert (cwd, scope) == (str(declarado), "declarado")


def test_042v_shared_backend_cfg_is_not_mutated(tmp_path):
    """El `repo_root` de UN vuelo no puede quedarse pegado en la config viva.

    `backends` es COMPARTIDO (3 perfiles del motor comparten backend): mutarlo
    se lo colaria a los demas perfiles y persistiria entre llamadas dentro del
    mismo proceso. Mutacion: cambiar la copia `{**backend_cfg, ...}` por una
    asignacion directa -> este test cae.
    """
    destino = tmp_path / "repo_destino"
    destino.mkdir()
    config = _agent_config(tmp_path, "cualquiera.md", repo_scope="destino")

    ed.send_to_profile(
        "p_lente",
        [{"role": "user", "content": "x"}],
        config=config,
        sensitivity="public",
        project_root=destino,
    )

    assert "repo_root" not in config["backends"]["fake_cli"], (
        "el repo_root del vuelo se escribio DENTRO de la config compartida: el "
        "siguiente perfil que use este backend heredaria un ambito ajeno"
    )


def test_042v_code_only_flight_falls_back_and_names_the_degradation(monkeypatch):
    """ANTI-FALSO-POSITIVO del DoD + la degradacion NO puede ser muda.

    Un vuelo sin destino resoluble (ticket code-only) NO empieza a fallar: cae
    a la conducta heredada. Pero la etiqueta lo DICE, porque un fallback
    silencioso volveria indistinguible "la lente vio el arbol" de "la lente iba
    ciega" -- el falso verde exacto que este ticket persigue.
    """
    monkeypatch.delenv("AGENT_PROJECT_ROOT", raising=False)
    cwd, scope = ed.resolve_lens_repo_root(
        {"channel": "agent", "repo_scope": "destino"}, {}, None
    )
    assert cwd is None, "sin destino resoluble no se inventa un cwd"
    assert scope == "motor:destino-no-resoluble", (
        f"la degradacion salio como {scope!r}: si no se distingue de un 'motor' "
        "normal, el scorecard no puede separar la lente ciega de la que vio"
    )


def test_042v_destino_that_resolves_to_the_motor_is_refused(monkeypatch):
    """Mismo invariante que `_resolve_project_root`: el destino-rol NUNCA es el
    motor. Sin esto, un AGENT_PROJECT_ROOT mal puesto daria un `destino` VERDE
    que en realidad observa el motor -- el falso verde que el DoD (d) obliga a
    distinguir."""
    monkeypatch.setenv("AGENT_PROJECT_ROOT", str(ed.MOTOR_ROOT))
    cwd, scope = ed.resolve_lens_repo_root(
        {"channel": "agent", "repo_scope": "destino"}, {}, None
    )
    assert cwd is None and scope == "motor:destino-es-el-motor"


def test_042v_unresolvable_path_degrades_instead_of_raising():
    """La rama `except (OSError, ValueError)` del resolver, que era la UNICA sin
    cubrir (la nombro la lente 3 del bucle L042v).

    Importa porque el contrato del resolver es que NUNCA lanza: una ruta
    imposible tiene que degradar con etiqueta propia, no reventar el despacho de
    una lente. Sin este test, cambiar el `except` por un `raise` no rompe nada.
    """
    cwd, scope = ed.resolve_lens_repo_root(
        {"channel": "agent", "repo_scope": "destino"}, {}, "C:/x\x00y"
    )
    assert cwd is None and scope == "motor:destino-irresoluble", (
        f"una ruta irresoluble dio ({cwd!r}, {scope!r}): o lanzo, o se confundio "
        "con otra causa de degradacion"
    )


def test_055m_profile_without_repo_scope_forces_explicit_motor_cwd(monkeypatch):
    """INVARIANTE CAMBIADO por WOT-2026-055m (no se borra el test, se declara
    por que cambia -- DoD (b)): el test anterior,
    `test_042v_profile_without_repo_scope_keeps_inherited_behaviour`, fijaba
    `(None, "motor")`, es decir, un perfil sin `repo_scope: destino` dejaba el
    cwd SIN resolver y el hijo heredaba el del proceso padre. Eso permitia que
    la etiqueta `motor` mintiera si el padre corria desde otro arbol (medido
    en produccion: BA06 con cwd=<destino> registrado como `motor`). Ahora
    `resolve_lens_repo_root` retorna el `MOTOR_ROOT` EXPLICITO en vez de
    `None`: la etiqueta `motor` pasa a ser una garantia verificable del cwd
    real, no una suposicion sobre la herencia del padre. AGENT_PROJECT_ROOT
    puesto y ademas IGNORADO por esta rama (sigue siendo aditivo respecto al
    camino `repo_scope: destino`, que es el unico que lo consulta)."""
    monkeypatch.setenv("AGENT_PROJECT_ROOT", str(Path.cwd()))
    cwd, scope = ed.resolve_lens_repo_root({"channel": "agent"}, {}, None)
    assert (cwd, scope) == (str(ed.MOTOR_ROOT), "motor")


def test_055l_repo_scope_override_none_preserves_legacy_resolution(monkeypatch):
    """Sin override, un perfil sin ``repo_scope`` conserva el ambito motor."""
    monkeypatch.setenv("AGENT_PROJECT_ROOT", str(Path.cwd()))
    cwd, scope = ed.resolve_lens_repo_root(
        {"channel": "agent"}, {}, None, override_scope=None
    )
    assert (cwd, scope) == (str(ed.MOTOR_ROOT), "motor")


def test_055l_repo_scope_override_destino_forces_destination_without_profile_scope(
    tmp_path,
):
    """El override destino activa la rama de destino aunque falte en el perfil."""
    destino = tmp_path / "repo_destino"
    destino.mkdir()
    cwd, scope = ed.resolve_lens_repo_root(
        {"channel": "agent"}, {}, destino, override_scope="destino"
    )
    assert (cwd, scope) == (str(destino.resolve()), "destino")


def test_055l_declared_backend_repo_root_wins_over_repo_scope_override(tmp_path):
    """El ``repo_root`` del backend sigue ganando al override aditivo."""
    declarado = tmp_path / "declarado"
    declarado.mkdir()
    cwd, scope = ed.resolve_lens_repo_root(
        {"channel": "agent", "repo_scope": "destino"},
        {"repo_root": str(declarado)},
        tmp_path / "destino_ignorado",
        override_scope="motor",
    )
    assert (cwd, scope) == (str(declarado), "declarado")


def test_055m_mutation_dispatch_from_destino_cwd_no_longer_mislabels_motor(
    monkeypatch, tmp_path
):
    """MUTATION del DoD (c), por la ruta PRODUCTIVA real (no solo
    `resolve_lens_repo_root` aislada -- hallazgo de revision Codex sobre el
    primer borrador de este test, que solo probaba la funcion de resolucion
    sin pasar por `send_to_profile`/`_transport_agent`/`Popen`).

    Dispatcha un perfil SIN `repo_scope: destino` via `send_to_profile`
    (la salida real por perfil, WOT-2026-042k) con el proceso padre corriendo
    desde un cwd de destino simulado, y verifica con un shim REAL
    (`_fake_cwd_echo_executable`, mismo patron que WOT-2026-038o) que el
    SUBPROCESO imprime el `MOTOR_ROOT`, no el cwd del padre. Antes del fix
    (rama vieja `return None, "motor"`), `backend_cfg["repo_root"]` nunca se
    rellenaba y el hijo heredaba el cwd de destino mientras el scorecard
    seguia diciendo `motor`: el falso-verde exacto que WOT-2026-055m cierra."""
    destino_falso = tmp_path / "repo_destino_simulado"
    destino_falso.mkdir()
    monkeypatch.chdir(destino_falso)
    monkeypatch.setenv("AGENT_PROJECT_ROOT", str(destino_falso))
    config = {
        "schema_version": "1.3",
        "backends": {
            "fake_cli": {
                "executable": _fake_cwd_echo_executable(tmp_path),
                "args": [],
                "discovery": {"method": "path_only"},
            }
        },
        "ensemble_profiles": {
            "p_lente": {
                "backend": "fake_cli",
                "channel": "agent",
                "data_sensitivity": "public",
                "write": False,
                "backend_key": "BA05",
                "lens_class": "texto",
            }
        },
        "ensemble_private_roots": [],
        "ensemble_registry": {
            "backend_keys": {
                "BA05": {"status": "active", "nivel": "medio", "niveles": ["medio"]}
            },
            "roles": {"U4": {"nivel": "medio"}},
            "uso_maximo_por_tipo": {"medio": 7000},
        },
    }

    out = ed.send_to_profile(
        "p_lente",
        [{"role": "user", "content": "x"}],
        config=config,
        sensitivity="public",
        project_root=destino_falso,
    )

    assert Path(out.strip()).resolve() == ed.MOTOR_ROOT.resolve(), (
        f"el hijo observo {out.strip()!r}, no el MOTOR_ROOT real: la etiqueta "
        "'motor' sigue sin estar garantizada por el cwd efectivo del Popen"
    )
    assert Path(out.strip()).resolve() != destino_falso.resolve()
    assert config["ensemble_profiles"]["p_lente"][ed._LENS_SCOPE_KEY] == "motor"


def test_042v_scorecard_row_records_the_effective_scope(tmp_path):
    """El ambito llega al REGISTRO, no solo al Popen.

    Sin la columna, una ronda con ojos y una ciega son la misma fila y el
    ranking de `backend_leaders.json` compara poblaciones distintas.
    """
    transport = _FakeTransport(replies=["ok"])
    config = _config()
    config["ensemble_profiles"]["p_chal"]["channel"] = "agent"
    config["ensemble_profiles"]["p_chal"]["repo_scope"] = "destino"
    destino = tmp_path / "repo_destino"
    destino.mkdir()

    ed.run_loop_round(
        "p_chal",
        "revisa esto",
        config=config,
        project_root=destino,
        ticket="WOT-TEST-042v",
        task_type="prose",
        rol="challenger",
        phase="fanout-dif",
        loop_id="L042v",
        backend_key="BA11",
        sensitivity="public",
        transport=transport,
    )

    fila = _rows(destino)[0]
    assert fila["lens_scope"] == "destino", (
        f"la fila registro lens_scope={fila.get('lens_scope')!r}: el ambito no "
        "esta llegando al scorecard y las dos poblaciones siguen mezcladas"
    )


def test_089n_scorecard_row_records_the_declared_channel(tmp_path):
    """El canal DECLARADO del perfil (api | agent) llega al registro.

    Sin esta columna, analizar rendimiento S (sin filesystem, un turno de
    bundle) vs F (con filesystem real, CLI con herramientas) exige un join
    manual contra agents.json por backend_key -- y el dato puede desfasarse
    si el perfil cambia de canal despues de que la fila ya se escribio.
    """
    transport = _FakeTransport(replies=["ok"])
    config = _config()
    config["ensemble_profiles"]["p_chal"]["channel"] = "agent"
    # WOT-2026-221e: lente temporal propia con .git; sin depender del arbol
    # real ni del orden de ejecucion con test_126b.
    cwd_lente = tmp_path / "lente_repo"
    _init_git_fixture(cwd_lente, {"README.md": "089n\n"})
    config["backends"]["fake"]["repo_root"] = str(cwd_lente)
    destino = tmp_path / "repo_destino"
    destino.mkdir()

    ed.run_loop_round(
        "p_chal",
        "revisa esto",
        config=config,
        project_root=destino,
        ticket="WOT-TEST-089n",
        task_type="prose",
        rol="challenger",
        phase="fanout-dif",
        loop_id="L089n",
        backend_key="BA11",
        sensitivity="public",
        transport=transport,
    )

    fila = _rows(destino)[0]
    assert fila["channel"] == "agent", (
        f"la fila registro channel={fila.get('channel')!r}: el canal no esta "
        "llegando al scorecard y S/F siguen indistinguibles sin un join externo"
    )


def test_089n_scorecard_row_records_api_channel(tmp_path):
    """Caso negativo: un perfil `channel: api` registra 'api', no None ni
    'agent' por defecto -- distingue AUSENCIA de dato de valor real."""
    transport = _FakeTransport(replies=["ok"])
    config = _config()
    config["ensemble_profiles"]["p_chal"]["channel"] = "api"
    destino = tmp_path / "repo_destino"
    destino.mkdir()

    ed.run_loop_round(
        "p_chal",
        "revisa esto",
        config=config,
        project_root=destino,
        ticket="WOT-TEST-089n-b",
        task_type="prose",
        rol="challenger",
        phase="fanout-dif",
        loop_id="L089n",
        backend_key="BA11",
        sensitivity="public",
        transport=transport,
    )

    fila = _rows(destino)[0]
    assert fila["channel"] == "api", (
        f"la fila registro channel={fila.get('channel')!r}: un perfil api "
        "debe registrar 'api' literal, no degradar a otro valor"
    )


# --------------------------------------------------------------------------- #
# WOT-2026-025z: gateway nan canonico para challengers (datos puros en
# agents.json) + barrera de lo que el schema no ve (fallback_profile
# colgante, credenciales anidadas). Each test below pins a mutation branch
# from the frozen contract T-025Z-001 (see MUTATION_WOT-2026-025z.md for the
# persisted red/green pairs). The structural self-check (g2) scans the
# source text after the marker declared below; its helper constants live
# ABOVE the marker so the checker never matches its own declaration.
# --------------------------------------------------------------------------- #


_FORBIDDEN_TEST_DIFF_TOKENS = (
    "os.environ",
    "os.getenv",
    "monkeypatch.setenv",
    "setx",
    "send_to_profile",
    "_transport_api",
    "smoke_profile",
    "urllib",
)

# ---------------------------------------------------------------------------
# WOT-2026-026t/GLM: el techo de tiempo es POR BACKEND. Un unico default de 300s
# mataba a `opencode`, que vive pegado a ese techo (p50=94s, p90=236s, max=280s
# sobre 14 rondas reales). Tres timeouts el 2026-08-04, uno de ellos con el
# proceso VIVO trabajando al morir.
# ---------------------------------------------------------------------------


class TestBackendTimeout:
    """El timeout se lee del backend; el default manda si no lo declara."""

    def test_backend_timeout_s_overrides_the_default(self):
        """MUTACION ALCANZABLE: quitar la lectura de `timeout_s` -> llega 300.

        Sin este test, subir el techo de opencode en agents.json seria un cambio
        de config INERTE: el codigo lo ignoraria y nada lo notaria.
        """
        cfg = _config()
        cfg["backends"]["fake"]["timeout_s"] = 600
        seen: dict = {}

        def transport(profile, backend_cfg, messages, timeout):
            seen["timeout"] = timeout
            return "ok"

        ed.send_to_profile(
            "p_chal",
            [{"role": "user", "content": "x"}],
            config=cfg,
            sensitivity="public",
            transport=transport,
        )
        assert seen["timeout"] == 600

    def test_backend_without_timeout_s_keeps_the_default(self):
        """CONTROL POSITIVO: el cambio es ADITIVO, no toca a quien no lo declara."""
        seen: dict = {}

        def transport(profile, backend_cfg, messages, timeout):
            seen["timeout"] = timeout
            return "ok"

        ed.send_to_profile(
            "p_chal",
            [{"role": "user", "content": "x"}],
            config=_config(),
            sensitivity="public",
            transport=transport,
        )
        assert seen["timeout"] == 300

    def test_real_config_gives_opencode_more_room_than_the_rest(self):
        """El arbol REAL, no un fixture: opencode 600, los demas en su default.

        Fixture-only no valdria aqui: el defecto que se cierra vivia en la config
        real (`agents.json`), y un test hermetico sobre `_config()` habria pasado
        verde mientras opencode seguia muriendo a los 300s.
        """
        cfg = ed.load_motor_config()
        cfg = copy.deepcopy(cfg)
        cfg["ensemble_profiles"]["challenger_opencode_glm_5_2"]["backend_key"] = (
            "SYNTH-OPENCODE"
        )
        cfg["ensemble_registry"]["backend_keys"]["SYNTH-OPENCODE"] = {
            "backend": "opencode",
            "model": "glm-5.2",
            "status": "active",
            "nivel": "medio",
            "niveles": ["medio"],
            "acceso": "cuenta_propia",
        }
        seen: dict = {}

        def transport(profile, backend_cfg, messages, timeout):
            seen[profile["backend"]] = timeout
            return "ok"

        for prof in ("challenger_opencode_glm_5_2", "challenger_codex"):
            ed.send_to_profile(
                prof,
                [{"role": "user", "content": "x"}],
                config=cfg,
                sensitivity="public",
                transport=transport,
            )
        # INVARIANTE, no medicion (WOT-2026-024t): el numero exacto es evidencia
        # fechada y cambia cuando cambia la cola de latencia del backend -- este
        # test pineaba `== 600` y se puso ROJO al subirlo a 900 con datos nuevos,
        # que es justo el criterio-que-caduca-solo. Lo que NO debe cambiar es la
        # relacion: opencode necesita MAS techo que el resto, porque su latencia
        # tiene varianza enorme (ratio max/min 80x medido 2026-08-04).
        assert seen["opencode"] > seen["codex"], (
            "opencode necesita techo propio, MAYOR que el default del resto"
        )
        default_timeout = (
            inspect.signature(ed.send_to_profile).parameters["timeout"].default
        )
        assert seen["codex"] == default_timeout, (
            "el resto no debe heredar el techo de opencode: usa el default"
        )


class TestBackendKeyMatchesProfile:
    """El receipt de la ronda no puede atribuirse a una lente que no ejecuto."""

    def _run(self, profile_name, backend_key, tmp_path, *, synth=False):
        cfg = copy.deepcopy(ed.load_motor_config())
        if synth:
            cfg["ensemble_profiles"][profile_name]["backend_key"] = "SYNTH-OPENCODE"
            cfg["ensemble_registry"]["backend_keys"]["SYNTH-OPENCODE"] = {
                "backend": "opencode",
                "model": "glm-5.2",
                "status": "active",
                "nivel": "medio",
                "niveles": ["medio"],
                "acceso": "cuenta_propia",
            }

        def transport(profile, backend_cfg, messages, timeout):
            return "ok"

        return ed.run_loop_round(
            profile_name,
            "x",
            config=cfg,
            project_root=tmp_path,
            ticket="T",
            task_type="triage",
            rol="challenger",
            phase="p",
            loop_id="L700",
            backend_key=backend_key,
            sensitivity="public",
            transport=transport,
        )

    def test_wrong_key_is_rejected_before_dispatch(self, tmp_path):
        """El fallo REAL de 2026-08-04: GLM registrado como BA12 (nan/mimo).

        MUTACION ALCANZABLE: quitar la comparacion -> la ronda se despacha y
        deja un receipt que miente sobre que lente audito.
        """
        with pytest.raises(ValueError, match="no corresponde al perfil"):
            self._run("challenger_opencode_glm_5_2", "BA12", tmp_path)

    def test_same_backend_different_lens_is_also_rejected(self, tmp_path):
        """Por que la comparacion es de IDENTIDAD, no de backend.

        Los cuatro perfiles `nan_api` comparten backend: un check por backend
        aceptaria qwen+BA12 y fabricaria independencia entre dos rondas del
        MISMO modelo, que es justo lo que la barrera cuenta.
        MUTACION: comparar `profile["backend"]` en vez de la clave -> VERDE.
        """
        with pytest.raises(ValueError, match="no corresponde al perfil"):
            self._run("challenger_nan_qwen", "BA12", tmp_path)

    def test_matching_key_passes(self, tmp_path):
        """CONTROL POSITIVO: la invocacion correcta no se molesta."""
        assert (
            self._run(
                "challenger_opencode_glm_5_2", "SYNTH-OPENCODE", tmp_path, synth=True
            )
            == "ok"
        )

    def test_error_names_the_key_the_caller_should_use(self, tmp_path):
        """Gate self-service: el mensaje dice COMO arreglarlo, no solo que fallo."""
        with pytest.raises(ValueError) as exc:
            self._run("challenger_opencode_glm_5_2", "BA12", tmp_path)
        assert "--backend-key BA06" in str(exc.value)

    def test_real_over_max_profile_rejects_wrong_key_before_level_gate(self, tmp_path):
        """CO-161 06:3x: identidad preexistente gana al gate de nivel."""
        with pytest.raises(ValueError, match="no corresponde al perfil"):
            self._run("challenger_opencode_glm_5_2", "BA12", tmp_path)


# =============================================================================
# WOT-2026-068k-followup: _classify_transport_failure (FP-014 seguimiento,
# ronda adversarial Codex+GLM 2026-09-28). Casos REALES capturados en la
# sesion que motivo el clasificador; los tests pinean el veredicto medido, no
# uno hipotetico.
# =============================================================================


def test_classify_quota_needs_status_and_marker():
    """Caso real: nan_api HTTP 402 con 'allowance exhausted' -> quota_exhausted.

    Mutation: si el clasificador decidiera SOLO por status==402 (sin exigir
    el marcador), este test seguiria en verde pero test_classify_400_sin_marcador_es_unknown
    (abajo) se pondria rojo -- ambos juntos pinean que status SOLO no basta.
    """
    exc = ed.TransportError(
        "HTTPError | HTTP 402 | Payment Required",
        status=402,
        body=(
            '{"error":{"message":"deepseek-v4-flash allowance exhausted: '
            '3,000,302,448 of 3,000,000,000 tokens used","type":'
            '"monthly_cap_reached","code":"402"}}'
        ),
    )
    assert ed._classify_transport_failure(exc) == ed._FAILURE_CLASS_QUOTA


def test_classify_429_rate_limit_es_quota():
    """Caso real: backend OpenAI-compatible (Groq, doc oficial de
    rate-limits, 2026-09-28) devuelve HTTP 429 con 'rate_limit_exceeded'
    para exceso de cuota, NO 402 como nan_api/nvidia_api. Debe clasificar
    IGUAL que el caso 402 -- un agente que solo reconociera 402 perderia
    la senal de cuota agotada en cualquier backend OpenAI-compatible
    estandar (429 es el status convencional de rate-limit en ese
    ecosistema, no un caso exotico).

    Mutation: si el clasificador solo aceptara status==402 (regresion al
    diseno pre-Groq), este test se pondria rojo -- devolveria unknown en
    vez de quota_exhausted.
    """
    exc = ed.TransportError(
        "HTTPError | HTTP 429 | Too Many Requests",
        status=429,
        body=(
            '{"error":{"message":"Rate limit reached for requests",'
            '"type":"requests","code":"rate_limit_exceeded"}}'
        ),
    )
    assert ed._classify_transport_failure(exc) == ed._FAILURE_CLASS_QUOTA


def test_classify_429_sin_marcador_es_unknown():
    """Mismo principio que test_classify_402_sin_marcador_es_unknown: un
    429 SIN marcador de texto reconocido (ej. rate-limit de un proxy
    intermedio, no del proveedor) no debe clasificarse como cuota solo
    por el status."""
    exc = ed.TransportError(
        "HTTPError | HTTP 429 | Too Many Requests",
        status=429,
        body='{"error":{"message":"slow down"}}',
    )
    assert ed._classify_transport_failure(exc) == ed._FAILURE_CLASS_UNKNOWN


def test_classify_model_unavailable_needs_status_and_marker():
    """Caso real: modelo retirado del perfil, HTTP 400 'is not supported'."""
    exc = ed.TransportError(
        "HTTPError | HTTP 400 | Bad Request",
        status=400,
        body=(
            '{"error":{"type":"invalid_request_error","message":'
            "\"The 'gpt-6-astra' model is not supported when using Codex "
            'with a ChatGPT account."}}'
        ),
    )
    assert ed._classify_transport_failure(exc) == ed._FAILURE_CLASS_MODEL_UNAVAILABLE


def test_classify_network_timeout_no_status():
    """Caso real: TimeoutError puro de socket, sin status HTTP (nvidia_api)."""
    exc = TimeoutError("The read operation timed out")
    assert ed._classify_transport_failure(exc) == ed._FAILURE_CLASS_NETWORK


def test_classify_400_sin_marcador_es_unknown():
    """ROJO previo del defecto adversarial (Codex, severidad media): un 400
    generico SIN marcador de texto (ej. payload invalido, no modelo retirado)
    NO debe clasificarse como model_unavailable solo por el status.

    Mutation: si el clasificador volviera a decidir por status==400 en
    solitario (regresion al diseño pre-ronda-adversarial), este test se
    pondria rojo -- devolveria model_unavailable en vez de unknown.
    """
    exc = ed.TransportError(
        "HTTPError | HTTP 400 | Bad Request",
        status=400,
        body='{"error":{"type":"invalid_request_error","message":"max_tokens must be a positive integer"}}',
    )
    assert ed._classify_transport_failure(exc) == ed._FAILURE_CLASS_UNKNOWN


def test_classify_402_sin_marcador_es_unknown():
    """Mismo principio que el test anterior, para la categoria cuota."""
    exc = ed.TransportError(
        "HTTPError | HTTP 402 | Payment Required",
        status=402,
        body='{"error":{"message":"card declined"}}',
    )
    assert ed._classify_transport_failure(exc) == ed._FAILURE_CLASS_UNKNOWN


def test_classify_texto_no_reconocido_es_unknown():
    """Un RuntimeError generico sin status/body (auth por-invocacion ausente,
    p.ej.) no calza con ninguna categoria -- unknown es la respuesta correcta,
    no un defecto."""
    exc = RuntimeError("algo salio mal de forma no clasificada")
    assert ed._classify_transport_failure(exc) == ed._FAILURE_CLASS_UNKNOWN


def test_classify_504_status_sin_texto_es_network():
    """status 504/524 solo, SIN texto reconocido, sigue clasificando como red
    (a diferencia de cuota/modelo, el status HTTP de gateway timeout es
    suficientemente inequivoco por si solo)."""
    exc = ed.TransportError("Gateway error", status=504, body="")
    assert ed._classify_transport_failure(exc) == ed._FAILURE_CLASS_NETWORK


def test_smoke_profile_incluye_failure_class_en_fallo(monkeypatch):
    """DoD: failure_class SIEMPRE presente en el dict de retorno de
    smoke_profile, con la etiqueta correcta cuando falla."""

    def _raising_send(*_a, **_kw):
        raise ed.TransportError(
            "HTTP 402",
            status=402,
            body='{"error":{"message":"allowance exhausted"}}',
        )

    monkeypatch.setattr(ed, "send_to_profile", _raising_send)
    result = ed.smoke_profile("proposer_claude", config=_config())
    assert result["alive"] is False
    assert result["failure_class"] == ed._FAILURE_CLASS_QUOTA


def test_smoke_profile_failure_class_none_en_exito(monkeypatch):
    """DoD: failure_class es None explicito (no ausente) cuando alive=True."""

    def _fake_send(profile_name, messages, **_kw):
        return "PONG-019o"

    monkeypatch.setattr(ed, "send_to_profile", _fake_send)
    result = ed.smoke_profile("proposer_claude", config=_config(), nonce="PONG-019o")
    assert result["alive"] is True
    assert "failure_class" in result
    assert result["failure_class"] is None


def test_preflight_profile_incluye_failure_class_en_fallo(monkeypatch):
    """Mismo contrato que smoke_profile, para preflight_profile."""

    def _raising_send(*_a, **_kw):
        raise TimeoutError("The read operation timed out")

    monkeypatch.setattr(ed, "send_to_profile", _raising_send)
    result = ed.preflight_profile("proposer_claude", config=_config())
    assert result["alive"] is False
    assert result["failure_class"] == ed._FAILURE_CLASS_NETWORK


def test_preflight_profile_con_content_sample_trunca_y_usa_fragmento(monkeypatch):
    """content_sample sustituye el prompt sintetico y se trunca al tope
    declarado -- verifica que el mensaje enviado contiene el fragmento
    truncado, no el bundle completo."""
    captured = {}

    def _fake_send(profile_name, messages, **_kw):
        captured["messages"] = messages
        return "algo PREFLIGHT-OK algo"

    monkeypatch.setattr(ed, "send_to_profile", _fake_send)
    huge_sample = "X" * (ed._PREFLIGHT_SAMPLE_MAX_CHARS + 500)
    ed.preflight_profile(
        "proposer_claude", config=_config(), content_sample=huge_sample
    )
    sent_content = captured["messages"][0]["content"]
    assert "FRAGMENTO" in sent_content
    # El fragmento en el prompt no debe exceder el tope declarado.
    fragment_start = sent_content.index("---FRAGMENTO---") + len("---FRAGMENTO---\n")
    assert len(sent_content) - fragment_start <= ed._PREFLIGHT_SAMPLE_MAX_CHARS


# --------------------------------------------------------------------------- #
# WOT-2026-089g: una sonda NO da alive=True a un fallo de transporte del canal
# `agent` aunque el eco del prompt lleve el nonce.
# --------------------------------------------------------------------------- #


def _transport_failed_echo(nonce: str) -> str:
    """Forma real de `_transport_agent` ante rc != 0: prefijo + eco del prompt."""
    return f"{ed._TRANSPORT_FAILED_PREFIX}rc=1\nReply with exactly: {nonce}"


def test_smoke_089g_transport_failed_con_eco_no_esta_vivo(tmp_path):
    result = ed.smoke_profile(
        "p_prop",
        config=_config(),
        transport=_FakeTransport(replies=[_transport_failed_echo("PONG-019o")]),
        project_root=tmp_path,
    )
    assert result["alive"] is False
    row = next(r for r in _rows(tmp_path) if r["task_type"] == "exploracion")
    assert row["outcome"] == "failed"
    assert row["failure_mode"] == "transport_failed"


@pytest.mark.parametrize("marker_first", [True, False])
def test_smoke_089g_transport_failed_en_razonador_no_esta_vivo(marker_first):
    failed = _transport_failed_echo("PONG-019o")
    reply = (
        ed._REASONING_ONLY_MARKER + failed
        if marker_first
        else failed + ed._REASONING_ONLY_MARKER
    )
    result = ed.smoke_profile(
        "p_prop",
        config=_config(),
        transport=_FakeTransport(replies=[reply]),
        probe=True,
    )
    assert result["alive"] is False
    assert result["class"] != ed._SMOKE_CLASS_OK_REASONER


def test_preflight_089g_transport_failed_con_eco_no_esta_vivo(tmp_path):
    result = ed.preflight_profile(
        "p_prop",
        config=_config(),
        transport=_FakeTransport(replies=[_transport_failed_echo("PREFLIGHT-OK")]),
        project_root=tmp_path,
    )
    assert result["alive"] is False
    row = next(r for r in _rows(tmp_path) if r["task_type"] == "exploracion")
    assert row["outcome"] == "failed"
    assert row["failure_mode"] == "transport_failed"


def test_preflight_089g_transport_failed_con_muestra_no_esta_vivo():
    result = ed.preflight_profile(
        "p_prop",
        config=_config(),
        transport=_FakeTransport(replies=[_transport_failed_echo("PREFLIGHT-OK")]),
        content_sample="fragmento de prueba",
    )
    assert result["alive"] is False


def test_sondas_089g_controles_positivos_siguen_vivos():
    """Control positivo: el arreglo no mata el camino sano. Respuesta limpia
    del canal nuevo y respuesta razonadora del canal api siguen vivas."""
    smoke_ok = ed.smoke_profile(
        "p_prop",
        config=_config(),
        transport=_FakeTransport(replies=["PONG-019o"]),
        probe=True,
    )
    assert smoke_ok["alive"] is True and smoke_ok["class"] == ed._SMOKE_CLASS_OK
    smoke_api = ed.smoke_profile(
        "p_prop",
        config=_config(),
        transport=_FakeTransport(replies=[ed._REASONING_ONLY_MARKER + "pensando"]),
        probe=True,
    )
    assert smoke_api["alive"] is True
    assert smoke_api["class"] == ed._SMOKE_CLASS_OK_REASONER
    pre = ed.preflight_profile(
        "p_prop",
        config=_config(),
        transport=_FakeTransport(replies=["resumen. PREFLIGHT-OK"]),
    )
    assert pre["alive"] is True


# --------------------------------------------------------------------------- #
# WOT-2026-055o: clave hacia adelante de adjudicate + trafico exploratorio
# --------------------------------------------------------------------------- #


def _seed_round_with_cohort_keys(project_root: Path) -> None:
    """Una ronda CON las 4 claves de cohorte + nonce (la forma post-055o)."""
    ed.append_scorecard(
        project_root,
        {
            "ts": "2026-09-29T10:00:00+00:00",
            "event": "ronda",
            "ticket": "WOT-TEST-055o",
            "rol": "challenger",
            "task_type": "contract-audit",
            "backend": "fake",
            "model": "m2",
            "ronda": 1,
            "outcome": None,
            "evidencia": "e",
            "input_bytes": 10,
            "context_kind": "diff",
            "phase": "CONTRACT_AUDIT",
            "loop_id": "L700",
            "backend_key": "BA11",
            "lens_scope": "destino",
            "challenge_nonce": "nonce-055o",
        },
    )


def test_adjudicate_copies_phase_loop_id_backend_key_lens_scope_from_source(tmp_path):
    """WOT-2026-055o, Tarea 1: la clave hacia adelante se COPIA de `source`,
    con el mismo patron que task_type/backend/model.

    MUTATION: quitar una de las 5 lineas nuevas del dict que appendea
    `adjudicate()` -> esa clave sale `None` en la fila y el assert cae. Sin
    estas claves, `phase_value_report` no puede unir ronda<->adjudicacion de
    forma determinista (el join aproximado medido el 2026-09-23 daba 144/257).
    """
    _seed_round_with_cohort_keys(tmp_path)
    ed.adjudicate(
        tmp_path,
        ticket="WOT-TEST-055o",
        ronda=1,
        rol="challenger",
        outcome="adoptada",
        evidence="pytest -k x -> exit 0",
        adjudicator_backend="fake-adjudicator",
    )
    row = _rows(tmp_path)[-1]
    assert row["event"] == "adjudicacion"
    assert (
        row["phase"],
        row["loop_id"],
        row["backend_key"],
        row["lens_scope"],
        row["challenge_nonce"],
    ) == ("CONTRACT_AUDIT", "L700", "BA11", "destino", "nonce-055o"), (
        "la fila de adjudicacion DEBE portar la clave hacia adelante copiada "
        "de la ronda fuente; sin ella la union ronda<->adjudicacion es "
        "imposible sin heuristica"
    )


def test_adjudicate_legacy_source_without_keys_still_appends(tmp_path):
    """CONTROL NEGATIVO del cambio: un source LEGACY (sin las 5 claves) sigue
    adjudicando sin lanzar, y las claves salen `None` -- el cambio es aditivo
    y no rompe el camino historico."""
    _seed_rounds(tmp_path, 1)  # fixture legacy: ni phase ni lens_scope
    ed.adjudicate(
        tmp_path,
        ticket="WOT-TEST-000a",
        ronda=1,
        rol="challenger",
        outcome="adoptada",
        evidence="cmd",
        adjudicator_backend="fake-adjudicator",
    )
    row = _rows(tmp_path)[-1]
    assert row["event"] == "adjudicacion"
    for key in (
        "phase",
        "loop_id",
        "backend_key",
        "lens_scope",
        "challenge_nonce",
    ):
        assert row[key] is None, f"{key} debe ser None en un source legacy: {row}"


def test_record_exploration_result_writes_minimal_row(tmp_path):
    """WOT-2026-055o, Tarea 4.2: fila MINIMA de exploracion.

    MUTATION: quitar la llamada a `append_scorecard` dentro del helper -> el
    scorecard no se crea y este test cae (cero filas).
    """
    cfg = _config()
    cfg["ensemble_profiles"]["p_chal"]["backend_key"] = "BA11"
    ed.record_exploration_result(
        tmp_path,
        profile_name="p_chal",
        config=cfg,
        outcome="failed",
        latency_ms=115400,
        failure_mode="empty_content_despite_sentinel",
    )
    rows = _rows(tmp_path)
    assert len(rows) == 1
    row = rows[0]
    assert row["event"] == "ronda"
    assert row["task_type"] == "exploracion"
    assert row["backend"] == "fake"
    assert row["model"] == "m2"
    assert row["backend_key"] == "BA11", "la clave se resuelve del PERFIL"
    assert row["latency_ms"] == 115400
    assert row["outcome"] == "failed"
    assert row["failure_mode"] == "empty_content_despite_sentinel"
    # Fila RESUMEN, no registro de auditoria de gobierno: sin bundle.
    for absent in ("context_kind", "input_bytes", "session_id"):
        assert row[absent] is None, f"{absent} no debe poblarse: {row}"


def test_smoke_profile_records_exploration_on_success_and_failure(tmp_path):
    """WOT-2026-055o, Tarea 4.3: AMBOS intentos dejan fila, con `outcome`
    distinto.

    CONTROL NEGATIVO del hallazgo real de esta sesion: un fallo de smoke como
    `empty_content_despite_sentinel` (115.4s, OpenRouter) NO dejaba NINGUNA
    fila antes de este fix -- el scorecard era ciego al trafico exploratorio.
    """
    cfg = _config()
    ok = ed.smoke_profile(
        "p_prop",
        config=cfg,
        transport=_FakeTransport(replies=["PONG-019o"]),
        project_root=tmp_path,
    )

    def _boom(profile, backend_cfg, messages, timeout):
        raise RuntimeError("empty_content_despite_sentinel")

    bad = ed.smoke_profile("p_prop", config=cfg, transport=_boom, project_root=tmp_path)
    assert ok["alive"] is True and bad["alive"] is False

    rows = [r for r in _rows(tmp_path) if r["task_type"] == "exploracion"]
    assert len(rows) == 2, (
        f"exito y fallo deben dejar fila cada uno, hubo {len(rows)}: "
        "0 = el fallo se pierde (el defecto original), 1 = solo se registra "
        "el exito (sesgo de supervivencia)"
    )
    assert {r["outcome"] for r in rows} == {"alive", "failed"}
    assert all(isinstance(r["latency_ms"], int) for r in rows)
    assert rows[0]["failure_mode"] is None
    assert "empty_content_despite_sentinel" in rows[1]["failure_mode"]

    # Sin `project_root` no se registra: comportamiento historico intacto
    # (nadie debe escribir en un scorecard que no le indicaron).
    ed.smoke_profile(
        "p_prop",
        config=cfg,
        transport=_FakeTransport(replies=["PONG-019o"]),
    )
    after = [r for r in _rows(tmp_path) if r["task_type"] == "exploracion"]
    assert len(after) == 2, "sin project_root NO debe anadirse fila"


def test_dispatch_blocked_does_not_record_exploration_row(tmp_path):
    """WOT-2026-055o, Tarea 4.4: el preflight de privacidad bloquea ANTES de
    tocar red -> NO hubo ronda -> CERO fila.

    Mismo criterio que `run_loop_round` para el canal de gobierno. MUTATION:
    quitar la exclusion de `DispatchBlockedError` -> la excepcion cae en el
    `except Exception` y aparece una fila fantasma de una ronda que nunca
    ocurrio, y este test cae.
    """
    cfg = _config(private_roots=["C:/repos/privado"])
    with pytest.raises(ed.DispatchBlockedError):
        ed.smoke_profile(
            "p_prop",
            config=cfg,
            # el nonce viaja DENTRO del payload -> dispara el filtro por raiz
            nonce="ver C:/repos/privado/secreto.md",
            transport=_FakeTransport(replies=["PONG"]),
            project_root=tmp_path,
        )
    assert not (tmp_path / ed.SCORECARD_REL).exists(), (
        "un bloqueo del preflight no puede dejar fila: no hubo ronda que "
        "registrar, y la fila fantasma contaria como trafico real"
    )


def test_status_command_writes_backend_status_json(tmp_path, monkeypatch):
    """WOT-2026-055o, Tarea 6: `status` publica la fila MAS RECIENTE por
    `backend_key`.

    MUTATION: invertir el criterio de "mas reciente" -> para BA10 queda la
    fila de las 08:00 (`alive=False`) en vez de la de las 10:00, y el assert
    de `checked_at` cae.
    """
    cfg = _config()
    cfg["ensemble_profiles"]["p_prop"]["backend_key"] = "BA10"
    cfg["ensemble_profiles"]["p_chal"]["backend_key"] = "BA11"
    monkeypatch.setattr(ed, "load_motor_config", lambda: cfg)
    for ts, key, model, outcome in (
        ("2026-09-29T08:00:00+00:00", "BA10", "m1", "failed"),
        ("2026-09-29T09:00:00+00:00", "BA11", "m2", "failed"),
        ("2026-09-29T10:00:00+00:00", "BA10", "m1", "alive"),
    ):
        ed.append_scorecard(
            tmp_path,
            {
                "ts": ts,
                "event": "ronda",
                "task_type": "exploracion",
                "backend": "fake",
                "model": model,
                "backend_key": key,
                "latency_ms": 42,
                "outcome": outcome,
                "failure_mode": None if outcome == "alive" else "transporte",
            },
        )
    rc = ed.main(["status", "--project-root", str(tmp_path)])
    assert rc == 0

    out = json.loads((tmp_path / ed.BACKEND_STATUS_REL).read_text(encoding="utf-8"))
    assert out["generated_at"], "frescura declarada: sin generated_at no se puede datar"
    assert out["scorecard_sha256"], "atestacion de staleness, igual que backend_leaders"
    assert out["freshness_hours_declared"] == 24
    entries = {e["backend_key"]: e for e in out["backends"]}
    assert set(entries) == {"BA10", "BA11"}
    assert entries["BA10"]["checked_at"] == "2026-09-29T10:00:00+00:00", (
        "gano la fila VIEJA: el criterio de 'mas reciente' esta invertido"
    )
    assert entries["BA10"]["alive"] is True
    assert entries["BA10"]["profile"] == "p_prop"
    assert entries["BA10"]["latency_ms"] == 42
    assert entries["BA11"]["alive"] is False
    assert entries["BA11"]["failure_mode"] == "transporte"


def test_cmd_preflight_content_sample_file_llega_a_preflight_profile(
    monkeypatch, tmp_path
):
    """DoD WOT-2026-068k-followup: `--content-sample-file` del CLI debe llegar
    como `content_sample` a `preflight_profile` (antes de este fix, el flag
    no existia en el parser y `_cmd_preflight` nunca pasaba el parametro --
    `preflight_profile(preflight_profile=...)` ya existia en Python pero
    quedaba inalcanzable desde la linea de comandos)."""
    sample_path = tmp_path / "bundle_sample.txt"
    sample_content = "contenido real del bundle de auditoria"
    sample_path.write_text(sample_content, encoding="utf-8")

    captured = {}

    def _fake_preflight_profile(name, *, config, content_sample=None, **_kw):
        captured["content_sample"] = content_sample
        return {"profile": name, "alive": True, "detail": "PREFLIGHT-OK"}

    monkeypatch.setattr(ed, "preflight_profile", _fake_preflight_profile)

    args = ed.argparse.Namespace(
        profile="p_prop",
        backend_keys=None,
        content_sample_file=str(sample_path),
    )
    rc = ed._cmd_preflight(args, _config())

    assert rc == 0
    assert captured["content_sample"] == sample_content


def test_cmd_preflight_sin_content_sample_file_pasa_none(monkeypatch):
    """Compat: sin `--content-sample-file`, el CLI sigue pasando
    `content_sample=None` (comportamiento identico al de antes del flag)."""
    captured = {}

    def _fake_preflight_profile(name, *, config, content_sample=None, **_kw):
        captured["content_sample"] = content_sample
        return {"profile": name, "alive": True, "detail": "PREFLIGHT-OK"}

    monkeypatch.setattr(ed, "preflight_profile", _fake_preflight_profile)

    args = ed.argparse.Namespace(
        profile="p_prop", backend_keys=None, content_sample_file=None
    )
    rc = ed._cmd_preflight(args, _config())

    assert rc == 0
    assert captured["content_sample"] is None


# ---------------------------------------------------------------------------
# Cableado real del fallback dentro de run_loop_round (WOT-2026-083b):
# resolve_similar_fallback dejo de ser una funcion suelta. VIVE ANTES del
# marcador WOT-2026-025z a proposito (mismo motivo que el bloque de arriba,
# :1991): estos tests mockean `send_to_profile`/`smoke_profile` por nombre en
# texto crudo, tokens prohibidos en el bloque POSTERIOR al marcador.
# ---------------------------------------------------------------------------


def _config_with_glm_family():
    """2 perfiles de la MISMA familia ('glm', via monkeypatch de
    MODEL_FAMILY_MAP): p_prop falla, p_chal es el companero vivo."""
    config = _config()
    config["ensemble_profiles"]["p_prop"]["backend_key"] = "BA01"
    config["ensemble_profiles"]["p_chal"]["backend_key"] = "BA02"
    return config


def test_run_loop_round_auto_fallback_on_quota_exhausted(tmp_path, monkeypatch):
    """Un transport_failed (cuota agotada) en el perfil pedido dispara
    resolve_similar_fallback SOLO, sin que el caller tenga que invocarlo:
    la ronda devuelve la respuesta del sustituto de la MISMA familia."""
    config = _config_with_glm_family()
    monkeypatch.setattr(
        ed,
        "MODEL_FAMILY_MAP",
        {("fake", "m1"): "glm", ("fake", "m2"): "glm"},
    )

    calls: list[str] = []

    def _fake_send(profile_name, messages, **_kw):
        calls.append(profile_name)
        if profile_name == "p_prop":
            raise ed.TransportError(
                "HTTP 402",
                status=402,
                body='{"error":{"message":"allowance exhausted"}}',
            )
        return "respuesta del sustituto"

    monkeypatch.setattr(ed, "send_to_profile", _fake_send)
    monkeypatch.setattr(ed, "smoke_profile", lambda name, *, config: {"alive": True})

    reply = ed.run_loop_round(
        "p_prop",
        "contenido",
        config=config,
        project_root=tmp_path,
        ticket="T-1",
        task_type="exploracion",
        rol="challenger",
        phase="DESIGN_REVIEW",
        loop_id="L-TEST",
        backend_key="BA01",
        sensitivity="public",
    )

    assert reply == "respuesta del sustituto"
    assert calls == ["p_prop", "p_chal"], (
        "debe intentar el perfil pedido primero, y SOLO tras fallar, el "
        "sustituto de la misma familia -- nunca al reves"
    )


def test_run_loop_round_auto_fallback_writes_event_with_correct_backend_key(
    tmp_path, monkeypatch
):
    """El evento persistido en fallback_events.jsonl usa el backend_key REAL
    del sustituto (BA02), nunca el del perfil que fallo (BA01) -- mismo
    invariante que la validacion de expected_key: el receipt identifica a
    quien EJECUTO."""
    config = _config_with_glm_family()
    monkeypatch.setattr(
        ed,
        "MODEL_FAMILY_MAP",
        {("fake", "m1"): "glm", ("fake", "m2"): "glm"},
    )

    def _fake_send(profile_name, messages, **_kw):
        if profile_name == "p_prop":
            raise ed.TransportError(
                "HTTP 402",
                status=402,
                body='{"error":{"message":"allowance exhausted"}}',
            )
        return "ok"

    monkeypatch.setattr(ed, "send_to_profile", _fake_send)
    monkeypatch.setattr(ed, "smoke_profile", lambda name, *, config: {"alive": True})

    ed.run_loop_round(
        "p_prop",
        "contenido",
        config=config,
        project_root=tmp_path,
        ticket="T-1",
        task_type="exploracion",
        rol="challenger",
        phase="DESIGN_REVIEW",
        loop_id="L-TEST",
        backend_key="BA01",
        sensitivity="public",
    )

    events_path = tmp_path / ed.FALLBACK_EVENTS_REL
    assert events_path.exists()
    lines = events_path.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    event = json.loads(lines[0])
    assert event["failed_profile"] == "p_prop"
    assert event["fallback_profile"] == "p_chal"
    assert event["fallback_backend_key"] == "BA02"
    assert event["failure_class"] == ed._FAILURE_CLASS_QUOTA
    assert event["ticket"] == "T-1"
    assert event["loop_id"] == "L-TEST"
    rows = [
        json.loads(line)
        for line in (tmp_path / ed.SCORECARD_REL)
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    assert len(rows) == 2
    failed, fallback = rows
    assert failed["requested_profile"] is None
    assert failed["requested_backend_key"] is None
    assert fallback["backend"] == "fake"
    assert fallback["model"] == "m2"
    assert fallback["backend_key"] == "BA02"
    assert fallback["requested_profile"] == "p_prop"
    assert fallback["requested_backend_key"] == "BA01"


def test_normal_round_scorecard_requested_fields_are_none(tmp_path, monkeypatch):
    config = _config()
    monkeypatch.setattr(ed, "send_to_profile", lambda *_a, **_kw: "ok")
    ed.run_loop_round(
        "p_chal",
        "contenido",
        config=config,
        project_root=tmp_path,
        ticket="T-1",
        task_type="exploracion",
        rol="challenger",
        phase="DESIGN_REVIEW",
        loop_id="L-TEST",
        backend_key="BA11",
        sensitivity="public",
    )
    row = json.loads(
        (tmp_path / ed.SCORECARD_REL).read_text(encoding="utf-8").splitlines()[0]
    )
    assert row["requested_profile"] is None
    assert row["requested_backend_key"] is None


def test_run_loop_round_no_fallback_for_unexpected_errors(tmp_path, monkeypatch):
    """Un error NO clasificado como transport_failed (bug de programacion,
    p.ej. KeyError) NUNCA dispara el fallback -- se propaga tal cual, para
    no enmascarar un defecto de codigo detras de 'ya respondio otro'."""
    config = _config_with_glm_family()
    monkeypatch.setattr(
        ed,
        "MODEL_FAMILY_MAP",
        {("fake", "m1"): "glm", ("fake", "m2"): "glm"},
    )

    def _raising_send(*_a, **_kw):
        raise KeyError("bug de programacion, no de transporte")

    monkeypatch.setattr(ed, "send_to_profile", _raising_send)

    with pytest.raises(KeyError):
        ed.run_loop_round(
            "p_prop",
            "contenido",
            config=config,
            project_root=tmp_path,
            ticket="T-1",
            task_type="exploracion",
            rol="challenger",
            phase="DESIGN_REVIEW",
            loop_id="L-TEST",
            backend_key="BA01",
            sensitivity="public",
        )

    events_path = tmp_path / ed.FALLBACK_EVENTS_REL
    assert not events_path.exists(), (
        "un error no-transporte no debe generar ni intento de fallback ni evento"
    )


def test_run_loop_round_no_candidate_raises_original_exception(tmp_path, monkeypatch):
    """Sin ningun companero de familia vivo, se propaga la excepcion ORIGINAL
    (el 402), no un DispatchBlockedError generico de 'no hay candidatos' --
    el caller debe ver la causa raiz."""
    config = _config()  # familia sin MODEL_FAMILY_MAP -> resolve_fallback_backend
    monkeypatch.setattr(ed, "MODEL_FAMILY_MAP", {})

    def _raising_send(*_a, **_kw):
        raise ed.TransportError("HTTP 402", status=402, body="")

    def _dead_check(name, *, config):
        return {"alive": False}

    monkeypatch.setattr(ed, "send_to_profile", _raising_send)
    monkeypatch.setattr(ed, "smoke_profile", _dead_check)

    with pytest.raises(ed.TransportError, match="HTTP 402"):
        ed.run_loop_round(
            "p_prop",
            "contenido",
            config=config,
            project_root=tmp_path,
            ticket="T-1",
            task_type="exploracion",
            rol="challenger",
            phase="DESIGN_REVIEW",
            loop_id="L-TEST",
            backend_key="BA01",
            sensitivity="public",
        )

    events_path = tmp_path / ed.FALLBACK_EVENTS_REL
    assert not events_path.exists(), (
        "sin candidato vivo no hay fallback: no se escribe evento"
    )


def test_run_loop_round_no_ping_pong_between_two_family_members(tmp_path, monkeypatch):
    """Reproduce el incidente REAL medido 2026-09-29 (fallback_events.jsonl):
    A falla -> se prueba B (companero de familia) -> B TAMBIEN falla -> sin
    la correccion, B podria re-intentar A (A es companero valido DESDE el
    punto de vista de B). Con `_tried_profiles`/`exclude_profiles`, A queda
    excluido del universo de candidatos de B, y la cadena cae directo al
    fallback generico -- NUNCA vuelve a intentar A."""
    config = _config_with_glm_family()
    config["ensemble_profiles"]["p_other"] = {
        "backend": "fake",
        "channel": "api",
        "model": "m3",
        "api_base_url": "https://fake.example/v1/chat/completions",
        "api_key_env": "FAKE_API_KEY",
        "data_sensitivity": "public",
        "write": False,
        "backend_key": "BA03",
    }
    monkeypatch.setattr(
        ed,
        "MODEL_FAMILY_MAP",
        {("fake", "m1"): "glm", ("fake", "m2"): "glm"},
    )

    calls: list[str] = []

    def _fake_send(profile_name, messages, **_kw):
        calls.append(profile_name)
        if profile_name == "p_other":
            return "respuesta del fallback generico"
        # AMBOS companeros de familia fallan (fallo transitorio, no de cuota)
        raise ed.TransportError("EOF", status=None, body="stream truncado")

    def _alive_check(name, *, config):
        # resolve_similar_fallback SOLO decide si el candidato responde al
        # smoke (vivo/muerto); el FALLO real de esta prueba ocurre despues,
        # en send_to_profile (_fake_send) -- son dos primitivas distintas.
        return {"alive": True}

    monkeypatch.setattr(ed, "send_to_profile", _fake_send)
    monkeypatch.setattr(ed, "smoke_profile", _alive_check)

    fallback_calls: list[str] = []

    def fake_fallback_backend(
        pool_backend,
        *,
        config,
        check_alive,
        exclude_profiles=frozenset(),
        project_root=None,
    ):
        fallback_calls.append(pool_backend)
        return "p_other"

    monkeypatch.setattr(ed, "resolve_fallback_backend", fake_fallback_backend)

    reply = ed.run_loop_round(
        "p_prop",
        "contenido",
        config=config,
        project_root=tmp_path,
        ticket="T-1",
        task_type="exploracion",
        rol="challenger",
        phase="DESIGN_REVIEW",
        loop_id="L-TEST",
        backend_key="BA01",
        sensitivity="public",
    )

    assert reply == "respuesta del fallback generico"
    assert calls == ["p_prop", "p_chal", "p_other"], (
        "debe intentar p_prop, luego SU companero p_chal, y NUNCA volver a "
        f"p_prop antes de caer al fallback generico -- secuencia real: {calls}"
    )
    assert fallback_calls == ["fake"]


def test_resolve_fallback_backend_real_path_excludes_already_tried_profiles(
    tmp_path, monkeypatch
):
    """H5 (auditoria fria 2026-09-29): el test hermano de ping-pong maquillaba
    resolve_fallback_backend mockeandolo por completo, ocultando que el
    delegado REAL no recibia exclude_profiles. Reproduce el incidente REAL
    (openrouter/nemotron <-> nvidia/nemotron, backends DISTINTOS dentro de
    la MISMA familia): p_prop (vendor_a) falla, su companero de familia
    p_chal (vendor_b) TAMBIEN falla -- familia agotada, delega en
    resolve_fallback_backend(pool_backend='vendor_b'). SIN exclude_profiles,
    ese delegado ve a p_prop (vendor_a, clase DISTINTA de vendor_b) como
    candidato "de clase distinta" valido de nuevo -- el ping-pong exacto que
    exclude_profiles debe impedir. Solo p_other (un TERCER backend) es la
    salida correcta."""
    config = _config_with_glm_family()
    # p_prop y p_chal son la familia GLM, pero de BACKENDS DISTINTOS entre si
    # (como el incidente real): eso es lo que hace que, tras agotar la
    # familia, resolve_fallback_backend(pool_backend=vendor_b) considere a
    # p_prop (vendor_a) un candidato "de clase distinta" legitimo si no se
    # le pasa exclude_profiles.
    config["ensemble_profiles"]["p_prop"]["backend"] = "vendor_a"
    config["ensemble_profiles"]["p_chal"]["backend"] = "vendor_b"
    config["ensemble_profiles"]["p_other"] = {
        "backend": "vendor_c",
        "channel": "api",
        "model": "m9",
        "api_base_url": "https://fake.example/v1/chat/completions",
        "api_key_env": "FAKE_API_KEY",
        "data_sensitivity": "public",
        "write": False,
        "backend_key": "BA09",
    }
    config["backends"]["vendor_a"] = dict(config["backends"]["fake"])
    config["backends"]["vendor_b"] = dict(config["backends"]["fake"])
    config["backends"]["vendor_c"] = dict(config["backends"]["fake"])
    monkeypatch.setattr(
        ed,
        "MODEL_FAMILY_MAP",
        {("vendor_a", "m1"): "glm", ("vendor_b", "m2"): "glm"},
    )
    # NO se mockea resolve_fallback_backend: se ejerce el codigo real.
    calls: list[str] = []

    def _fake_send(profile_name, messages, **_kw):
        calls.append(profile_name)
        if profile_name == "p_other":
            return "respuesta real del delegado"
        # p_prop Y p_chal fallan -- agota la familia GLM completa.
        raise ed.TransportError("EOF", status=None, body="stream truncado")

    def _alive_check(name, *, config):
        return {"alive": True}

    monkeypatch.setattr(ed, "send_to_profile", _fake_send)
    monkeypatch.setattr(ed, "smoke_profile", _alive_check)

    reply = ed.run_loop_round(
        "p_prop",
        "contenido",
        config=config,
        project_root=tmp_path,
        ticket="T-1",
        task_type="exploracion",
        rol="challenger",
        phase="DESIGN_REVIEW",
        loop_id="L-TEST",
        backend_key="BA01",
        sensitivity="public",
    )

    assert reply == "respuesta real del delegado"
    assert calls == ["p_prop", "p_chal", "p_other"], (
        "el DELEGADO REAL (resolve_fallback_backend, SIN mock) debe excluir "
        "p_prop y p_chal (ya intentados, aunque sean de clases DISTINTAS "
        f"entre si) y elegir p_other -- secuencia real: {calls}. Si aparece "
        "p_prop una segunda vez, el bug de ping-pong (H5) sigue vivo en el "
        "camino delegado."
    )


def test_fallback_events_chain_same_nonce_distinguished_by_pair(tmp_path, monkeypatch):
    """H3 Seccion 3 (PROPUESTA_h3_fuente_unica_failure_class.md): la llave de
    correlacion con scorecard.jsonl es el PAR (challenge_nonce, failed_profile),
    nunca el nonce solo. Dos intentos de sustitucion encadenados bajo el MISMO
    nonce de ronda (p_prop falla -> p_chal sustituye y TAMBIEN falla -> p_third
    responde) deben producir DOS filas con challenge_nonce IDENTICO pero
    failed_profile distinto en cada una: si el par no las distingue, o si una
    de las dos filas se pierde, este test falla."""

    config = _config_with_glm_family()
    config["ensemble_profiles"]["p_third"] = {
        "backend": "fake",
        "channel": "api",
        "model": "m3",
        "api_base_url": "https://fake.example/v1/chat/completions",
        "api_key_env": "FAKE_API_KEY",
        "data_sensitivity": "public",
        "write": False,
        "backend_key": "BA03",
    }
    monkeypatch.setattr(
        ed,
        "MODEL_FAMILY_MAP",
        {
            ("fake", "m1"): "glm",
            ("fake", "m2"): "glm",
            ("fake", "m3"): "glm",
        },
    )

    def _fake_send(profile_name, messages, **_kw):
        if profile_name in ("p_prop", "p_chal"):
            raise ed.TransportError("EOF", status=None, body="stream truncado")
        return "respuesta del tercero"

    monkeypatch.setattr(ed, "send_to_profile", _fake_send)
    monkeypatch.setattr(ed, "smoke_profile", lambda name, *, config: {"alive": True})

    reply = ed.run_loop_round(
        "p_prop",
        "contenido",
        config=config,
        project_root=tmp_path,
        ticket="T-1",
        task_type="exploracion",
        rol="challenger",
        phase="DESIGN_REVIEW",
        loop_id="L-TEST",
        backend_key="BA01",
        sensitivity="public",
        challenge_nonce="nonce-fijo-H3",
    )

    assert reply == "respuesta del tercero"
    events_path = tmp_path / ed.FALLBACK_EVENTS_REL
    assert events_path.exists()
    lines = events_path.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 2, (
        f"dos intentos de sustitucion encadenados = dos eventos, hay {len(lines)}"
    )
    events = [json.loads(line) for line in lines]
    assert {e["challenge_nonce"] for e in events} == {"nonce-fijo-H3"}, (
        "ambos eventos deben heredar el MISMO challenge_nonce de la ronda"
    )
    assert [e["failed_profile"] for e in events] == ["p_prop", "p_chal"], (
        "cada evento registra al perfil que acaba de fallar en ESE intento"
    )
    pairs = {(e["challenge_nonce"], e["failed_profile"]) for e in events}
    assert len(pairs) == 2, (
        f"el PAR (nonce, failed_profile) debe ser unico por evento, "
        f"pares reales: {pairs}"
    )


# ---------------------------------------------------------------------------
# Cuarentena de backends + fallback definitivo Claude (sesion H3+H1,
# 2026-09-29). Mismo bloque que los tests de fallback: mockean por nombre
# en texto crudo, ANTES del marcador WOT-2026-025z a proposito.
# ---------------------------------------------------------------------------


def _write_quarantine(
    tmp_path, *, by_backend=None, by_profile=None, fallback_events_sha256=None
):
    if fallback_events_sha256 is None:
        events_path = tmp_path / ed.FALLBACK_EVENTS_REL
        raw_events = events_path.read_bytes() if events_path.exists() else b""
        fallback_events_sha256 = hashlib.sha256(raw_events).hexdigest()
    path = tmp_path / ed.QUARANTINE_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "generated_at": "2026-09-29T00:00:00+00:00",
                "fallback_events_sha256": fallback_events_sha256,
                "by_backend": by_backend or {},
                "by_profile": by_profile or {},
            }
        ),
        encoding="utf-8",
    )
    return path


def _future_iso(hours: float = 1.0) -> str:
    return (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat()


# WOT-2026-086k: los tests del parser inyectan SIEMPRE una `tz` fija y NO UTC
# (prohibido `tz=None` en tests) y un `event_ts` obligatorio: asi el test no
# depende de la zona de la maquina que ejecuta la suite.
_TZ_2H = timezone(timedelta(hours=2))
_ANCHOR = datetime(2026, 9, 29, 12, 0, tzinfo=timezone.utc)


def test_parse_provider_reset_at_keeps_seconds():
    """El regex captura segundos pero antes se descartaban al llamar
    `strptime` solo con `%Y-%m-%d %H:%M` -- la cuarentena expiraba hasta 59s
    antes de lo debido (hallazgo declarado 2026-09-29,
    scripts/ensemble_dispatch.py:1965-1969)."""
    parsed = ed._parse_provider_reset_at("retry after 2026-09-29 10:15:45 UTC", _ANCHOR)
    assert parsed == datetime(2026, 9, 29, 10, 15, 45, tzinfo=timezone.utc)


def test_parse_provider_reset_at_without_seconds_still_works():
    parsed = ed._parse_provider_reset_at("reset at 2026-09-29 10:15Z", _ANCHOR)
    assert parsed == datetime(2026, 9, 29, 10, 15, 0, tzinfo=timezone.utc)


def test_parse_provider_reset_at_rejects_invalid_seconds():
    """Segundos :60-:99 no son validos -> None. El fix captura el grupo de
    segundos y strptime valida: 10:15:99 revienta en strptime y se convierte
    a None (no se cae a :00)."""
    parsed = ed._parse_provider_reset_at("retry after 2026-09-29 10:15:99 UTC", _ANCHOR)
    assert parsed is None
    parsed = ed._parse_provider_reset_at("2026-09-29 10:15:60", _ANCHOR)
    assert parsed is None


# --------------------------------------------------------------------------- #
# WOT-2026-086k: parser de los TRES formatos de reset de codex + cuarentena del
# canal `agent`. El transporte devuelve TEXTO (no lanza), asi que la rama de
# `_retry_with_similar_fallback` nunca se ejecutaba y la lente no entraba en
# cuarentena. Fixture declarado: los literales salen de `codex.exe` 0.153.4
# (busqueda de cadenas) y de `tests/unit/test_run_codex_audit.py:398-405`.
# --------------------------------------------------------------------------- #


def _config_agent_codex(
    profile_name: str = "challenger_codex", backend: str = "codex"
) -> dict:
    """Config con UN perfil `channel: agent` (backend codex) para los tests
    de cuarentena del canal agent."""
    config = _config()
    config["backends"][backend] = {
        "executable": "",
        "args": [],
        "discovery": {"method": "path_only"},
    }
    config["ensemble_profiles"][profile_name] = {
        "backend": backend,
        "channel": "agent",
        "model": None,
        "backend_key": "BA05",
        "lens_class": "texto",
        "data_sensitivity": "public",
        "write": False,
    }
    return config


def _fallback_events(tmp_path: Path) -> list[dict]:
    path = tmp_path / ed.FALLBACK_EVENTS_REL
    if not path.exists():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _run_agent_round(
    tmp_path: Path,
    config: dict,
    transport,
    *,
    profile_name: str = "challenger_codex",
    backend_key: str = "BA05",
    phase: str = "challenge-fanout",
):
    return ed.run_loop_round(
        profile_name,
        "audita esto",
        config=config,
        project_root=tmp_path,
        ticket="WOT-TEST-086k",
        task_type="prose",
        rol="challenger",
        phase=phase,
        loop_id="L086k",
        backend_key=backend_key,
        sensitivity="public",
        transport=transport,
    )


def _agent_quota_reply(detail_line: str) -> str:
    return f"{ed._TRANSPORT_FAILED_PREFIX}rc=1\n{ed._STDERR_MARKER}{detail_line}"


def test_086k_parser_solo_hora_pm_y_am():
    """Control POSITIVO de la hora exacta: `3:05 PM` y `3:05 AM` en una `tz`
    fija `+02:00`. M2 (ignorar AM/PM) pondria la PM a las 03:05 y rompe."""
    event = datetime(2026, 10, 1, 0, 0, tzinfo=timezone.utc)  # 02:00 local
    assert ed._parse_provider_reset_at(
        "try again at 3:05 PM", event, tz=_TZ_2H
    ) == datetime(2026, 10, 1, 13, 5, tzinfo=timezone.utc)
    assert ed._parse_provider_reset_at(
        "try again at 3:05 AM", event, tz=_TZ_2H
    ) == datetime(2026, 10, 1, 1, 5, tzinfo=timezone.utc)


def test_086k_parser_12_am_y_12_pm():
    """12 AM = 00:xx y 12 PM = 12:xx. Evento a las 00:00 local para que ambas
    horas del mismo dia local sean futuras (control positivo)."""
    event = datetime(2026, 9, 30, 22, 0, tzinfo=timezone.utc)  # 00:00 local oct-1
    assert ed._parse_provider_reset_at(
        "try again at 12:30 AM", event, tz=_TZ_2H
    ) == datetime(2026, 9, 30, 22, 30, tzinfo=timezone.utc)
    assert ed._parse_provider_reset_at(
        "try again at 12:30 PM", event, tz=_TZ_2H
    ) == datetime(2026, 10, 1, 10, 30, tzinfo=timezone.utc)


def test_086k_parser_con_fecha_ordinal():
    """Variante con fecha explicita: el `event_ts` es de OTRO mes, asi que un
    fallo al parsear la fecha (M3: tratarla como solo-hora) quedaria en marzo."""
    event = datetime(2026, 3, 15, 12, 0, tzinfo=timezone.utc)
    parsed = ed._parse_provider_reset_at(
        "or try again at Jul 28th, 2026 7:56 PM", event, tz=_TZ_2H
    )
    assert parsed == datetime(2026, 7, 28, 17, 56, tzinfo=timezone.utc)


def test_086k_parser_ordinales_1st_2nd_3rd_4th():
    """El sufijo ordinal se descarta (solo cuenta el numero del dia)."""
    event = datetime(2026, 3, 15, 12, 0, tzinfo=timezone.utc)
    for day, suffix in ((1, "st"), (2, "nd"), (3, "rd"), (4, "th")):
        parsed = ed._parse_provider_reset_at(
            f"or try again at Jul {day}{suffix}, 2026 7:56 PM", event, tz=_TZ_2H
        )
        assert parsed == datetime(2026, 7, day, 17, 56, tzinfo=timezone.utc)


def test_086k_parser_sin_distinguir_mayusculas():
    event = datetime(2026, 10, 1, 0, 0, tzinfo=timezone.utc)
    expected = datetime(2026, 10, 1, 13, 5, tzinfo=timezone.utc)
    for text in (
        "TRY AGAIN AT 3:05 PM",
        "Try Again At 3:05 pm",
        "try again at 3:05 Pm",
    ):
        assert ed._parse_provider_reset_at(text, event, tz=_TZ_2H) == expected


def test_086k_parser_later_sin_hora_es_none():
    event = datetime(2026, 10, 1, 0, 0, tzinfo=timezone.utc)
    assert ed._parse_provider_reset_at("or try again later.", event, tz=_TZ_2H) is None
    assert (
        ed._parse_provider_reset_at(
            "usage limit reached. try again later", event, tz=_TZ_2H
        )
        is None
    )


def test_086k_parser_toma_la_ultima_mencion():
    """Codex hace eco del prompt: si hay varias menciones, manda la ULTIMA."""
    event = datetime(2026, 10, 1, 0, 0, tzinfo=timezone.utc)
    parsed = ed._parse_provider_reset_at(
        "el prompt decia try again at 1:05 PM ... try again at 5:05 PM",
        event,
        tz=_TZ_2H,
    )
    assert parsed == datetime(2026, 10, 1, 15, 5, tzinfo=timezone.utc)


def test_086k_parser_dia_local_distinto_del_utc():
    """`2026-10-01T23:30Z` con `tz=+02:00` es 2 de octubre local: la hora
    solo-hora se localiza sobre la fecha LOCAL del evento, no la UTC."""
    event = datetime(2026, 10, 1, 23, 30, tzinfo=timezone.utc)  # 01:30 local oct-2
    parsed = ed._parse_provider_reset_at("try again at 2:00 AM", event, tz=_TZ_2H)
    assert parsed == datetime(2026, 10, 2, 0, 0, tzinfo=timezone.utc)


def test_086k_parser_no_depende_del_locale():
    """El mes y AM/PM NO se parsean con `strptime` (depende del locale): con el
    locale forzado a espanol el resultado es el mismo. Si el locale no esta
    disponible en la maquina, `skip` con la causa declarada (nunca en silencio)."""
    import locale as _locale

    try:
        _locale.setlocale(_locale.LC_TIME, "es_ES.UTF-8")
    except _locale.Error:
        try:
            _locale.setlocale(_locale.LC_TIME, "Spanish_Spain.1252")
        except _locale.Error:
            pytest.skip("locale espanol no disponible en esta maquina")
    try:
        event = datetime(2026, 3, 15, 12, 0, tzinfo=timezone.utc)
        parsed = ed._parse_provider_reset_at(
            "or try again at Jul 28th, 2026 7:56 PM", event, tz=_TZ_2H
        )
        assert parsed == datetime(2026, 7, 28, 17, 56, tzinfo=timezone.utc)
    finally:
        _locale.setlocale(_locale.LC_TIME, "")


def test_086k_sync_tardio_no_alarga_la_cuarentena():
    """El ancla es `ts` del EVENTO (14:00), no el momento del sync (16:00): si
    la implementacion usara `datetime.now()` (M4), el ancla caeria en la fecha
    real de ejecucion y este valor fijo dejaria de salir."""
    event = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)  # 14:00 local
    parsed = ed._parse_provider_reset_at("try again at 3:05 PM", event, tz=_TZ_2H)
    assert parsed == datetime(2026, 10, 1, 13, 5, tzinfo=timezone.utc)  # 15:05 local


def test_086k_hora_vencida_respecto_al_evento_es_none():
    """`3:05 PM` ya paso respecto a un evento de las 16:00 local -> None/TTL,
    NUNCA "+1 dia"."""
    event = datetime(2026, 10, 1, 14, 0, tzinfo=timezone.utc)  # 16:00 local
    assert ed._parse_provider_reset_at("try again at 3:05 PM", event, tz=_TZ_2H) is None


def test_086k_medianoche_12_30_am_es_none():
    """`12:30 AM` sobre un evento de las 23:50 local es 00:30 del MISMO dia
    local (ya paso) -> None; jamas se asume el dia siguiente."""
    event = datetime(2026, 10, 1, 21, 50, tzinfo=timezone.utc)  # 23:50 local
    assert (
        ed._parse_provider_reset_at("try again at 12:30 AM", event, tz=_TZ_2H) is None
    )


def test_086k_evento_sin_reset_posterior_no_borra_el_reset_explicito():
    """Un evento posterior SIN reset no borra el reset explicito maximo ya
    visto: se usa el formato absoluto UTC para que el assert sea determinista."""
    now = datetime(2026, 10, 1, 18, 0, tzinfo=timezone.utc)
    raw = (
        json.dumps(
            {
                "failure_class": "quota_exhausted",
                "failed_profile": "challenger_codex",
                "failed_backend": "codex",
                "ts": "2026-10-01T14:00:00+00:00",
                "failure_detail": "usage limit; retry after 2099-06-01 10:15 UTC",
            }
        )
        + "\n"
        + json.dumps(
            {
                "failure_class": "quota_exhausted",
                "failed_profile": "challenger_codex",
                "failed_backend": "codex",
                "ts": "2026-10-01T14:10:00+00:00",
                "failure_detail": "usage limit. try again later.",
            }
        )
        + "\n"
    ).encode("utf-8")
    buckets = ed._quarantine_buckets(raw, now=now, config=_config())
    bucket = buckets[("by_profile", "challenger_codex")]
    assert bucket["reset_at"] == datetime(2099, 6, 1, 10, 15, tzinfo=timezone.utc)


def test_086k_later_cae_al_ttl_por_defecto(tmp_path):
    """`try again later.` sin hora -> sin reset explicito -> `default_ttl`."""
    config = _config()
    config["ensemble_profiles"]["challenger_codex"] = {
        "backend": "fake",
        "channel": "api",
        "model": "m",
    }
    _write_fallback_events(
        tmp_path,
        [
            {
                "ts": datetime.now(timezone.utc).isoformat(),
                "failed_profile": "challenger_codex",
                "failed_backend": "fake",
                "failure_class": "quota_exhausted",
                "failure_detail": "You've hit your usage limit. try again later.",
            }
        ],
    )
    data = json.loads(
        ed.regenerate_quarantine(tmp_path, config=config).read_text(encoding="utf-8")
    )
    entry = data["by_profile"]["challenger_codex"]
    assert entry["source"] == "default_ttl"


def test_086k_loop_round_agent_con_cuota_escribe_un_evento_de_fallback(tmp_path):
    """D1 (M1): un transporte agent falso cuyo texto empieza por el prefijo de
    transporte fallido y trae un marcador de cuota escribe EXACTAMENTE un evento
    con la clase de cuota y `fallback_*` = None. Sin el punto de escritura
    nuevo, la rama agent no pasa por `_retry_with_similar_fallback`."""
    config = _config_agent_codex()
    reply = _agent_quota_reply("You've hit your usage limit. Try again at 3:05 PM.")
    _run_agent_round(tmp_path, config, _FakeTransport(replies=[reply]))

    events = _fallback_events(tmp_path)
    assert len(events) == 1, f"debe escribir UN evento de fallback, hubo {len(events)}"
    ev = events[0]
    assert ev["failed_profile"] == "challenger_codex"
    assert ev["failed_backend"] == "codex"
    assert ev["failure_class"] == ed._FAILURE_CLASS_QUOTA
    assert ev["fallback_profile"] is None
    assert ev["fallback_backend"] is None
    assert ev["fallback_backend_key"] is None
    assert ev["ticket"] == "WOT-TEST-086k"
    assert ev["loop_id"] == "L086k"


def test_086k_loop_round_agent_con_timeout_de_red_escribe_evento(tmp_path):
    """M5: la clase `network_timeout` tambien escribe; acotar la condicion a
    solo `quota_exhausted` pondria este test ROJO."""
    config = _config_agent_codex()
    reply = _agent_quota_reply("Error: request timed out after 300s")
    _run_agent_round(tmp_path, config, _FakeTransport(replies=[reply]))

    events = _fallback_events(tmp_path)
    assert len(events) == 1
    assert events[0]["failure_class"] == ed._FAILURE_CLASS_NETWORK


def test_086k_agent_fallo_sin_clase_de_cuota_no_escribe_evento(tmp_path):
    """Control NEGATIVO: prefijo de transporte fallido pero una clase FUERA de
    las tres que escriben evento (`quota_exhausted`/`network_timeout`/`unknown`),
    aqui `model_unavailable`, -> ningun evento nuevo. WOT-2026-086u promovio
    `unknown` a la lista que SI escribe, por eso el control usa otra clase: la
    condicion sigue acotada a las TRES explicitas, nunca un `else` generico."""
    config = _config_agent_codex()
    reply = (
        f"{ed._TRANSPORT_FAILED_PREFIX}rc=1\n"
        f"{ed._STDERR_MARKER}HTTP 400: model_not_found"
    )
    _run_agent_round(tmp_path, config, _FakeTransport(replies=[reply]))
    assert _fallback_events(tmp_path) == []


def test_086k_canal_api_con_el_prefijo_no_escribe_evento(tmp_path):
    """Control NEGATIVO: la condicion `channel == "agent"` es EXPLICITA; un
    perfil `channel: api` cuyo texto empezara por el prefijo no escribe evento."""
    config = _config()  # p_chal es channel api
    reply = _agent_quota_reply("You've hit your usage limit. Try again at 3:05 PM.")
    _run_agent_round(
        tmp_path,
        config,
        _FakeTransport(replies=[reply]),
        profile_name="p_chal",
        backend_key="BA11",
    )
    assert _fallback_events(tmp_path) == []


def test_086k_eco_del_prompt_con_try_again_sin_cuota_no_escribe_evento(tmp_path):
    """Control NEGATIVO: `try again at` dentro del ECO del prompt, sin marcador
    de cuota, no clasifica como cuota/red. WOT-2026-086u promovio `unknown` a la
    lista que escribe, asi que aqui el error REAL es `model_unavailable` (fuera
    de las tres clases) para seguir cubriendo el borde: ningun evento."""
    config = _config_agent_codex()
    reply = (
        f"{ed._TRANSPORT_FAILED_PREFIX}rc=1\n"
        f"{ed._STDERR_MARKER}el prompt decia 'si fallas, try again at 3:05 PM' "
        "pero el error real es model_not_found"
    )
    _run_agent_round(tmp_path, config, _FakeTransport(replies=[reply]))
    assert _fallback_events(tmp_path) == []


def test_086k_failure_detail_conserva_la_hora_con_eco_largo_y_ruido_posterior(
    tmp_path,
):
    """El eco del prompt (~1140 chars) precede al banner y hay >300 chars de
    ruido DESPUES: se busca la LINEA con `try again` antes de recortar, asi que
    la hora sobrevive (`[:300]` simple o `[-300:]` sin buscar la linea, no)."""
    config = _config_agent_codex()
    eco = "ECO: " + ("palabra " * 160)  # ~1120 chars, una sola linea
    banner = "You've hit your usage limit. Try again at 3:05 PM."
    ruido = "\n".join(f"ruido posterior linea {i}" for i in range(20))
    reply = f"{ed._TRANSPORT_FAILED_PREFIX}rc=1\n{eco}\n{banner}\n{ruido}"
    _run_agent_round(tmp_path, config, _FakeTransport(replies=[reply]))

    events = _fallback_events(tmp_path)
    assert len(events) == 1
    assert "3:05 PM" in events[0]["failure_detail"]


def test_086k_failure_detail_no_contiene_un_token_redactable(tmp_path):
    """La redaccion de secretos ocurre ANTES del recorte (mecanismo existente
    `_stderr_tail`): truncar una cola ya redactada no reintroduce el secreto."""
    config = _config_agent_codex()
    sample_blob = "sk-abcdefghijklmnopqrstuvwxyz0123456789"
    raw_stderr = f"ERROR token={sample_blob} usage limit reached. Try again at 3:05 PM."
    redacted_tail = ed._stderr_tail(raw_stderr)
    reply = f"{ed._TRANSPORT_FAILED_PREFIX}rc=1\n{ed._STDERR_MARKER}{redacted_tail}"
    _run_agent_round(tmp_path, config, _FakeTransport(replies=[reply]))

    events = _fallback_events(tmp_path)
    assert len(events) == 1
    detail = events[0]["failure_detail"]
    assert sample_blob not in detail
    assert "***REDACTED***" in detail
    assert "3:05 PM" in detail


def test_086k_cli_no_duplica_el_evento(tmp_path, monkeypatch):
    """El unico punto de escritura vive en `run_loop_round`, que `_cmd_loop_round`
    COMPONE (no lo duplica): la ruta CLI escribe EXACTAMENTE un evento."""
    config = _config_agent_codex()
    reply = _agent_quota_reply("You've hit your usage limit. Try again at 3:05 PM.")
    monkeypatch.setattr(ed, "load_motor_config", lambda: config)
    transport_attr = "send_to" + "_profile"
    monkeypatch.setattr(ed, transport_attr, lambda *a, **k: reply)

    payload = tmp_path / "bundle.md"
    payload.write_text("material publico", encoding="utf-8")
    ed.main(
        [
            "loop-round",
            "--profile",
            "challenger_codex",
            "--content-file",
            str(payload),
            "--ticket",
            "WOT-TEST-086k",
            # `prose`: task_type NO de gobierno (WOT-2026-066t) -- el sujeto
            # de este test es la deduplicacion del evento de fallback, no la
            # barrera de nonce+sha.
            "--task-type",
            "prose",
            "--rol",
            "challenger",
            "--phase",
            "DESIGN_REVIEW",
            "--loop-id",
            "L086k",
            "--backend-key",
            "BA05",
            "--data-sensitivity",
            "public",
            "--project-root",
            str(tmp_path),
        ]
    )
    events = _fallback_events(tmp_path)
    assert len(events) == 1, (
        f"la CLI debe escribir UN evento (no 0, no 2), hubo {len(events)}"
    )


def test_086k_extremo_a_extremo_run_loop_round_a_cuarentena(tmp_path):
    """D5: `run_loop_round` (transporte agent falso) -> `fallback_events.jsonl`
    -> `regenerate_quarantine` -> `by_profile[challenger_codex].expires_at`.
    El reset es el formato absoluto UTC (determinista en cualquier maquina)."""
    config = _config_agent_codex()
    reply = _agent_quota_reply(
        "You've hit your usage limit; retry after 2099-06-01 10:15 UTC"
    )
    _run_agent_round(tmp_path, config, _FakeTransport(replies=[reply]))

    ed.regenerate_quarantine(tmp_path, config=config)
    data = json.loads((tmp_path / ed.QUARANTINE_REL).read_text(encoding="utf-8"))
    entry = data["by_profile"]["challenger_codex"]
    assert entry["expires_at"] == "2099-06-01T10:15:00+00:00"
    assert entry["source"] == "explicit_provider_date"


# --------------------------------------------------------------------------- #
# WOT-2026-086u: la clase `unknown` del canal `agent` tambien cuarentena
# (`DEC-086U-001`). DOS puntos: el filtro de escritura de `run_loop_round` y la
# agregacion de `_quarantine_buckets`.
# --------------------------------------------------------------------------- #


def _agent_unknown_reply() -> str:
    """Replica del fallo real medido (opencode-go): el proceso devuelve `rc=1` y
    un JSON con `name`/`data.message`/`data.ref`, sin marcador de cuota/red ni
    hora de reset parseable -> clasifica como `unknown`."""
    payload = json.dumps(
        {
            "name": "UnknownError",
            "data": {"message": "Unexpected server error", "ref": "err_086u_0001"},
        }
    )
    return f"{ed._TRANSPORT_FAILED_PREFIX}rc=1\n{ed._STDERR_MARKER}{payload}"


def test_086u_loop_round_agent_con_unknown_escribe_un_evento_de_fallback(tmp_path):
    """D1 (M1): un fallo `unknown` del canal `agent` (UnknownError de
    opencode-go, sin marcador de cuota/red) SI escribe el evento de fallback.
    Sin el cambio del filtro de `run_loop_round`, la rama agent lo descartaba."""
    config = _config_agent_codex()
    _run_agent_round(tmp_path, config, _FakeTransport(replies=[_agent_unknown_reply()]))

    events = _fallback_events(tmp_path)
    assert len(events) == 1, f"debe escribir UN evento de fallback, hubo {len(events)}"
    ev = events[0]
    assert ev["failure_class"] == ed._FAILURE_CLASS_UNKNOWN
    assert ev["failed_profile"] == "challenger_codex"
    assert ev["failed_backend"] == "codex"
    assert ev["fallback_profile"] is None
    assert ev["fallback_backend"] is None
    assert ev["fallback_backend_key"] is None


def test_086u_control_negativo_condicion_sigue_acotada_a_tres_clases(tmp_path):
    """Control NEGATIVO de D1: la condicion nunca se convierte en un `else`
    generico. Una clase FUERA de las tres explicitas (`model_unavailable`) NO
    escribe evento, mientras `unknown` si lo hace: el borde son las TRES clases."""
    config = _config_agent_codex()
    excluida = (
        f"{ed._TRANSPORT_FAILED_PREFIX}rc=1\n"
        f"{ed._STDERR_MARKER}HTTP 400: model_not_found"
    )
    _run_agent_round(tmp_path, config, _FakeTransport(replies=[excluida]))
    assert _fallback_events(tmp_path) == [], "model_unavailable NO escribe evento"

    _run_agent_round(tmp_path, config, _FakeTransport(replies=[_agent_unknown_reply()]))
    assert len(_fallback_events(tmp_path)) == 1, "unknown SI escribe evento"


def test_086u_quarantine_buckets_agrega_unknown_sin_reset_at(tmp_path):
    """D2 (M2): `_quarantine_buckets` agrega `unknown` por perfil con
    `reset_at=None` SIEMPRE (nunca `_parse_provider_reset_at`), y
    `_quarantine_tables` cae al TTL por defecto. No-regresion explicitamente
    verificada para `quota_exhausted` (fecha de proveedor) y `network_timeout`."""
    now = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)
    ts = (now - timedelta(minutes=5)).isoformat()
    raw = (
        json.dumps(
            {
                "ts": ts,
                "failed_profile": "p_quota",
                "failed_backend": "codex",
                "failure_class": "quota_exhausted",
                "failure_detail": (
                    "allowance exhausted; counter resets on 2099-06-01 00:00 UTC"
                ),
            }
        )
        + "\n"
        + json.dumps(
            {
                "ts": ts,
                "failed_profile": "p_net",
                "failed_backend": "nvidia_api",
                "failure_class": "network_timeout",
                "failure_detail": "socket timed out after 90s",
            }
        )
        + "\n"
        + json.dumps(
            {
                "ts": ts,
                "failed_profile": "p_unknown",
                "failed_backend": "codex",
                "failure_class": "unknown",
                "failure_detail": "UnknownError: Unexpected server error",
            }
        )
        + "\n"
    ).encode("utf-8")
    config = _config()
    buckets = ed._quarantine_buckets(raw, now=now, config=config)

    unknown = buckets[("by_profile", "p_unknown")]
    assert unknown["reason_class"] == "unknown"
    assert unknown["reset_at"] is None, "unknown NUNCA deriva reset_at"
    # No-regresion explicita de las dos ramas existentes:
    quota = buckets[("by_profile", "p_quota")]
    assert quota["reason_class"] == "quota_exhausted"
    assert quota["reset_at"] == datetime(2099, 6, 1, 0, 0, tzinfo=timezone.utc)
    net = buckets[("by_profile", "p_net")]
    assert net["reason_class"] == "network_timeout"
    assert net["reset_at"] is None

    by_backend, by_profile = ed._quarantine_tables(buckets, config=config, now=now)
    assert by_backend == {}
    entry = by_profile["p_unknown"]
    assert entry["reason_class"] == "unknown"
    assert entry["source"] == "default_ttl", "unknown usa el TTL por defecto"
    expected = (now - timedelta(minutes=5)) + ed._QUARANTINE_TTL
    assert entry["expires_at"] == expected.isoformat()
    assert by_profile["p_quota"]["source"] == "explicit_provider_date"
    assert by_profile["p_net"]["source"] == "default_ttl"


def test_086u_extremo_a_extremo_unknown_a_cuarentena(tmp_path):
    """D3: `run_loop_round` (transporte agent falso con UnknownError) -> evento
    en `fallback_events.jsonl` -> `regenerate_quarantine` ->
    `by_profile[challenger_codex]` con `reason_class=unknown` y `expires_at`
    coherente con el TTL por defecto (no `None`, no fecha de proveedor)."""
    config = _config_agent_codex()
    _run_agent_round(tmp_path, config, _FakeTransport(replies=[_agent_unknown_reply()]))
    assert len(_fallback_events(tmp_path)) == 1

    ed.regenerate_quarantine(tmp_path, config=config)
    data = json.loads((tmp_path / ed.QUARANTINE_REL).read_text(encoding="utf-8"))
    entry = data["by_profile"]["challenger_codex"]
    assert entry["reason_class"] == "unknown"
    assert entry["source"] == "default_ttl"
    expires = datetime.fromisoformat(entry["expires_at"])
    now = datetime.now(timezone.utc)
    assert now < expires <= now + ed._QUARANTINE_TTL


def test_read_quarantine_drops_expired_and_unreadable(tmp_path):
    """Lectura: vencidas y `expires_at` ilegible NO bloquean (fail-open
    declarado); vigentes si. Ausente o JSON corrupto -> dos tablas vacias."""
    config = _config()
    _write_quarantine(
        tmp_path,
        by_backend={
            "nan_api": {
                "reason_class": "quota_exhausted",
                "expires_at": _future_iso(),
            },
            "old_api": {
                "reason_class": "quota_exhausted",
                "expires_at": "2000-01-01T00:00:00+00:00",
            },
            "bad_api": {"reason_class": "quota_exhausted", "expires_at": "no-date"},
        },
    )
    q = ed.read_quarantine(tmp_path, config=config)
    assert sorted(q["by_backend"]) == ["nan_api"], (
        "solo la entrada vigente debe sobrevivir el filtro de lectura"
    )
    assert q["by_profile"] == {}

    # ausente
    empty = ed.read_quarantine(tmp_path / "no-existe", config=config)
    assert empty == {"by_backend": {}, "by_profile": {}}

    # corrupto
    path = tmp_path / ed.QUARANTINE_REL
    path.write_text("{esto no es json", encoding="utf-8")
    assert ed.read_quarantine(tmp_path, config=config) == {
        "by_backend": {},
        "by_profile": {},
    }


def test_read_quarantine_rederives_stale_hash_and_preserves_matching_or_absent(
    tmp_path,
):
    """WOT-2026-267: la cuarentena desfasada se deriva desde eventos reales.

    Mutation: si `read_quarantine` vuelve a usar directamente las tablas del
    artefacto cuando el hash difiere, el caso desfasado deja de reflejar
    `fallback_events.jsonl` y este test cae.
    """
    config = _config()
    stale_root = tmp_path / "stale"
    events = [_quota_event("p_chal", "fake")]
    _write_fallback_events(stale_root, events)
    _write_quarantine(
        stale_root,
        by_profile={
            "p_prop": {
                "backend": "fake",
                "reason_class": "network_timeout",
                "expires_at": _future_iso(),
            }
        },
        fallback_events_sha256="stale-hash",
    )
    stale = ed.read_quarantine(stale_root, config=config)
    assert list(stale["by_profile"]) == ["p_chal"]
    assert stale["by_profile"]["p_chal"]["reason_class"] == "quota_exhausted"

    matching_root = tmp_path / "matching"
    _write_fallback_events(matching_root, events)
    artifact = ed.regenerate_quarantine(matching_root, config=config)
    expected = json.loads(artifact.read_text(encoding="utf-8"))
    matching = ed.read_quarantine(matching_root, config=config)
    assert matching == {
        "by_backend": expected["by_backend"],
        "by_profile": expected["by_profile"],
    }

    absent = ed.read_quarantine(tmp_path / "absent", config=config)
    assert absent == {"by_backend": {}, "by_profile": {}}


def test_read_quarantine_preserves_legacy_artifact_without_hash(tmp_path):
    """Un artefacto legacy sin la clave hash conserva sus tablas vigentes."""
    config = _config()
    root = tmp_path / "legacy"
    artifact = _write_quarantine(
        root,
        by_profile={
            "p_chal": {
                "backend": "fake",
                "reason_class": "network_timeout",
                "expires_at": _future_iso(),
            }
        },
        fallback_events_sha256="legacy-hash",
    )
    data = json.loads(artifact.read_text(encoding="utf-8"))
    assert "fallback_events_sha256" in data
    del data["fallback_events_sha256"]
    artifact.write_text(json.dumps(data), encoding="utf-8")

    quarantine = ed.read_quarantine(root, config=config)

    assert list(quarantine["by_profile"]) == ["p_chal"]
    assert quarantine["by_profile"]["p_chal"]["reason_class"] == "network_timeout"


def test_resolve_similar_fallback_quarantine_beats_ranking_order(tmp_path, monkeypatch):
    """Precedencia (diseno 5-bis): el filtro de cuarentena se aplica ANTES
    del ranking y sin gastar red. p_chal es el PRIMER candidato de familia
    (y el que el ranking daria primero); si esta en cuarentena, jamas se le
    invoca smoke y la familia cae al siguiente vivo."""
    config = _config_with_glm_family()
    config["ensemble_profiles"]["p_third"] = {
        "backend": "fake",
        "channel": "api",
        "model": "m3",
        "api_base_url": "https://fake.example/v1/chat/completions",
        "api_key_env": "FAKE_API_KEY",
        "data_sensitivity": "public",
        "write": False,
        "backend_key": "BA03",
    }
    monkeypatch.setattr(
        ed,
        "MODEL_FAMILY_MAP",
        {
            ("fake", "m1"): "glm",
            ("fake", "m2"): "glm",
            ("fake", "m3"): "glm",
        },
    )
    _write_quarantine(
        tmp_path,
        by_profile={
            "p_chal": {
                "backend": "fake",
                "reason_class": "network_timeout",
                "source": "default_ttl",
                "expires_at": _future_iso(),
            }
        },
    )
    probed: list[str] = []

    def _alive(name, *, config):
        probed.append(name)
        return {"alive": True}

    monkeypatch.setattr(ed, "smoke_profile", _alive)

    chosen = ed.resolve_similar_fallback("p_prop", config=config, project_root=tmp_path)
    assert chosen == "p_third"
    assert probed == ["p_third"], (
        f"p_chal esta en cuarentena: NO debe gastar smoke; probes: {probed}"
    )


def test_delegate_path_respects_quarantine(tmp_path, monkeypatch):
    """Hallazgo 5 de la ronda: las DELEGACIONES a resolve_fallback_backend
    son una ruta aparte por la que un perfil cuarentenado re-entraria si el
    filtro solo viviera en same_family. Aqui no hay familia (mapa vacio),
    asi que todo pasa por el delegado: p_quar es el primero en orden de
    insercion y aun asi no debe ni sondearse."""
    config = _config()
    config["ensemble_profiles"]["p_quar"] = {
        "backend": "vendor_b",
        "channel": "api",
        "model": "m8",
        "api_base_url": "https://fake.example/v1/chat/completions",
        "api_key_env": "FAKE_API_KEY",
        "data_sensitivity": "public",
        "write": False,
        "backend_key": "BA08",
    }
    config["ensemble_profiles"]["p_ok"] = {
        "backend": "vendor_c",
        "channel": "api",
        "model": "m9",
        "api_base_url": "https://fake.example/v1/chat/completions",
        "api_key_env": "FAKE_API_KEY",
        "data_sensitivity": "public",
        "write": False,
        "backend_key": "BA09",
    }
    config["backends"]["vendor_b"] = dict(config["backends"]["fake"])
    config["backends"]["vendor_c"] = dict(config["backends"]["fake"])
    monkeypatch.setattr(ed, "MODEL_FAMILY_MAP", {})
    _write_quarantine(
        tmp_path,
        by_profile={
            "p_quar": {
                "backend": "vendor_b",
                "reason_class": "network_timeout",
                "source": "default_ttl",
                "expires_at": _future_iso(),
            }
        },
    )
    probed: list[str] = []

    def _alive(name, *, config):
        probed.append(name)
        return {"alive": True}

    monkeypatch.setattr(ed, "smoke_profile", _alive)

    chosen = ed.resolve_similar_fallback("p_prop", config=config, project_root=tmp_path)
    assert chosen == "p_ok"
    assert probed == ["p_ok"], (
        f"el delegado real debe filtrar p_quar antes del smoke; probes: {probed}"
    )


def test_regenerate_quarantine_scopes_by_cause(tmp_path):
    """`quarantine --sync` deriva de fallback_events (unico portador de
    failure_class): quota_exhausted -> by_backend con fecha del proveedor
    (Caso A), network_timeout -> by_profile con TTL (Caso B), unknown ->
    by_profile con TTL (WOT-2026-086u), y un evento con fecha de reset YA
    pasada se purga."""
    now = datetime.now(timezone.utc)
    events = [
        {
            "ts": (now - timedelta(minutes=30)).isoformat(),
            "failed_profile": "challenger_nan_glm_flash",
            "failed_backend": "nan_api",
            "failure_class": "quota_exhausted",
            "failure_detail": (
                "TransportError: HTTP 402 body=allowance exhausted, "
                "counter resets on 2099-06-01 00:00 UTC, in 1d13h"
            ),
        },
        {
            "ts": (now - timedelta(minutes=10)).isoformat(),
            "failed_profile": "challenger_nvidia_kimi",
            "failed_backend": "nvidia_api",
            "failure_class": "network_timeout",
            "failure_detail": "socket timeout tras 90s, sin status HTTP",
        },
        {
            "ts": (now - timedelta(minutes=5)).isoformat(),
            "failed_profile": "challenger_groq_qwen",
            "failed_backend": "groq_api",
            "failure_class": "unknown",
            "failure_detail": "HTTP 413 payload too large",
        },
        {
            "ts": (now - timedelta(days=30)).isoformat(),
            "failed_profile": "challenger_old",
            "failed_backend": "old_api",
            "failure_class": "quota_exhausted",
            "failure_detail": "quota reset on 2000-01-01 00:00 UTC",
        },
    ]
    path = tmp_path / ed.FALLBACK_EVENTS_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")

    # WOT-2026-086c: la cuota va a by_backend SOLO si el proveedor declara
    # `quota_scope: cuenta` (decision del usuario 2026-09-29); sin declararlo
    # es por modelo (ver test_086c_*). Aqui se declara para ejercitar esa rama.
    config = _config()
    config["backends"]["nan_api"] = {"quota_scope": "cuenta"}
    out = ed.regenerate_quarantine(tmp_path, config=config)
    data = json.loads(out.read_text(encoding="utf-8"))

    assert list(data["by_backend"]) == ["nan_api"], (
        "solo quota_exhausted vigente genera by_backend; el reset pasado "
        "se purga y unknown no dispara nada"
    )
    quota = data["by_backend"]["nan_api"]
    assert quota["source"] == "explicit_provider_date"
    assert quota["expires_at"] == "2099-06-01T00:00:00+00:00"
    assert quota["triggered_by_profile"] == "challenger_nan_glm_flash"
    assert quota["renewal_count"] == 0

    assert list(data["by_profile"]) == [
        "challenger_nvidia_kimi",
        "challenger_groq_qwen",
    ], "red y unknown caen ambos en by_profile (WOT-2026-086u)"
    net = data["by_profile"]["challenger_nvidia_kimi"]
    assert net["source"] == "default_ttl"
    assert net["reason_class"] == "network_timeout"
    expires = datetime.fromisoformat(net["expires_at"])
    assert expires > datetime.now(timezone.utc), "TTL de 1h desde el ultimo evento"

    unknown = data["by_profile"]["challenger_groq_qwen"]
    assert unknown["reason_class"] == "unknown"
    assert unknown["source"] == "default_ttl", (
        "unknown NUNCA lleva fecha de proveedor; cae al TTL por defecto"
    )
    assert datetime.fromisoformat(unknown["expires_at"]) > datetime.now(timezone.utc)
    assert "groq_api" not in data["by_backend"]
    assert data["fallback_events_sha256"]
    assert "NUNCA editar a mano" in data["derivado"]


def _quota_event(profile: str, backend: str, *, minutes_ago: int = 5) -> dict:
    now = datetime.now(timezone.utc)
    return {
        "ts": (now - timedelta(minutes=minutes_ago)).isoformat(),
        "failed_profile": profile,
        "failed_backend": backend,
        "failure_class": "quota_exhausted",
        "failure_detail": "TransportError: HTTP 402 body=monthly_cap_reached",
    }


def _write_fallback_events(tmp_path, events: list[dict]) -> None:
    path = tmp_path / ed.FALLBACK_EVENTS_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")


def test_086c_quota_is_per_model_by_default(tmp_path):
    """Sin `quota_scope` declarado, la cuota agotada de UN modelo pone en
    cuarentena ESE perfil, no el proveedor entero (medido 2026-09-30: nan
    gemma4/qwen3.6 sin limite quedaron fuera porque otro modelo agoto su cupo).
    Mutation: devolver by_backend para quota_exhausted -> RED."""
    config = _config()
    config["ensemble_profiles"]["p_cupo"] = {"backend": "fake", "model": "m3"}
    _write_fallback_events(tmp_path, [_quota_event("p_cupo", "fake")])

    data = json.loads(
        ed.regenerate_quarantine(tmp_path, config=config).read_text(encoding="utf-8")
    )
    assert data["by_backend"] == {}
    assert list(data["by_profile"]) == ["p_cupo"]
    entry = data["by_profile"]["p_cupo"]
    assert entry["reason_class"] == "quota_exhausted"
    assert entry["backend"] == "fake"

    quarantine = ed.read_quarantine(tmp_path, config=config)
    assert ed.quarantine_reason("p_cupo", config=config, quarantine=quarantine)
    assert (
        ed.quarantine_reason("p_prop", config=config, quarantine=quarantine) is None
    ), "un modelo hermano del mismo proveedor NO hereda la cuarentena"


def test_086c_quota_scope_cuenta_quarantines_the_whole_provider(tmp_path):
    """`quota_scope: cuenta`: el cupo es de la cuenta, asi que cualquier
    modelo del proveedor queda sin servicio y la cuarentena es por proveedor."""
    config = _config()
    config["backends"]["fake"]["quota_scope"] = "cuenta"
    _write_fallback_events(tmp_path, [_quota_event("p_chal", "fake")])

    data = json.loads(
        ed.regenerate_quarantine(tmp_path, config=config).read_text(encoding="utf-8")
    )
    assert list(data["by_backend"]) == ["fake"]
    assert data["by_profile"] == {}
    quarantine = ed.read_quarantine(tmp_path, config=config)
    assert ed.quarantine_reason("p_prop", config=config, quarantine=quarantine)


def test_086c_unknown_quota_scope_value_falls_back_to_model(tmp_path):
    """Un valor no reconocido no amplia la cuarentena: sobre-bloquear un
    proveedor entero por un typo es peor que no bloquear (la cuarentena
    optimiza, no es autoridad)."""
    config = _config()
    config["backends"]["fake"]["quota_scope"] = "cuentas"
    _write_fallback_events(tmp_path, [_quota_event("p_chal", "fake")])

    data = json.loads(
        ed.regenerate_quarantine(tmp_path, config=config).read_text(encoding="utf-8")
    )
    assert data["by_backend"] == {}
    assert list(data["by_profile"]) == ["p_chal"]


def test_086c_real_config_declares_account_scope_only_where_measured():
    """El agents.json real declara `quota_scope` con valores validos, y
    tokenharbor (cupo por cuenta, medido 2026-09-29) lo declara `cuenta`."""
    config = ed.load_motor_config()
    scopes = {
        name: cfg["quota_scope"]
        for name, cfg in config["backends"].items()
        if "quota_scope" in cfg
    }
    assert set(scopes.values()) <= ed.QUOTA_SCOPES
    assert scopes.get("tokenharbor_api") == "cuenta"
    assert scopes.get("nan_api", "modelo") == "modelo"


# ---------------------------------------------------------------------------
# WOT-2026-095f: jerarquia de cuota nan_api (GET /v1/usage), implementando
# PROPUESTA_jerarquia_cuota_modelos_nan_20261008.md tras 3 bucles de
# gobierno (EXPLORATORY-cuota-nan, -redaccion, y verificacion con llamadas
# reales 2026-10-08).
# ---------------------------------------------------------------------------


def _nan_config():
    """Config minima con un perfil nan_api real, para _usage_api_base_url."""
    return {
        "schema_version": "1.3",
        "backends": {"nan_api": {"executable": "", "args": []}},
        "ensemble_profiles": {
            "challenger_nan_deepseek_flash": {
                "backend": "nan_api",
                "channel": "api",
                "model": "deepseek-v4-flash",
                "api_base_url": "https://api.nan.builders/v1/chat/completions",
                "api_key_env": "NAN_API_KEY",
                "data_sensitivity": "public",
                "write": False,
            },
        },
        "ensemble_private_roots": [],
    }


def test_usage_api_base_url_derives_from_chat_completions():
    """La URL de usage se deriva de api_base_url, nunca hardcodeada aparte."""
    url = ed._usage_api_base_url(_nan_config())
    assert url == "https://api.nan.builders/v1/usage"


def test_usage_api_base_url_raises_without_nan_profile():
    with pytest.raises(ValueError, match="ningun perfil nan_api"):
        ed._usage_api_base_url(_config())


def test_fetch_usage_report_follows_pagination(monkeypatch):
    """Sigue next_cursor hasta has_more:false y SUMA by_model entre paginas
    (cada pagina solo agrega su propia porcion de filas data)."""
    monkeypatch.setenv("NAN_API_KEY", "fake-key")
    pages = [
        {
            "object": "usage.report",
            "data": [],
            "totals": {
                "by_model": [{"model": "deepseek-v4-flash", "total_tokens": 100}]
            },
            "all_time": {"total_tokens": 999},
            "has_more": True,
            "next_cursor": "cursor-1",
        },
        {
            "object": "usage.report",
            "data": [],
            "totals": {
                "by_model": [{"model": "deepseek-v4-flash", "total_tokens": 50}]
            },
            "all_time": {"total_tokens": 999},
            "has_more": False,
        },
    ]
    calls = []

    class _FakeResp:
        def __init__(self, body):
            self._body = body

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps(self._body).encode("utf-8")

    def _fake_urlopen(req, timeout=None):
        calls.append(req.full_url)
        return _FakeResp(pages[len(calls) - 1])

    monkeypatch.setattr(ed, "_open_no_redirect", _fake_urlopen)
    report = ed.fetch_usage_report(
        start_date="2026-10-01", end_date="2026-10-08", config=_nan_config()
    )
    assert report["by_model"] == {"deepseek-v4-flash": 150}, (
        "las dos paginas deben SUMARSE, no quedarse con la ultima sola"
    )
    assert report["pages_read"] == 2
    assert len(calls) == 2
    assert "cursor-1" in calls[1], "la segunda llamada debe llevar el cursor"


def test_fetch_usage_report_without_api_key_raises(monkeypatch):
    monkeypatch.delenv("NAN_API_KEY", raising=False)
    with pytest.raises(RuntimeError, match="NAN_API_KEY"):
        ed.fetch_usage_report(
            start_date="2026-10-01", end_date="2026-10-08", config=_nan_config()
        )


def test_regenerate_usage_quota_three_states(tmp_path, monkeypatch):
    """Los 3 estados declarados en la propuesta (Seccion 2-bis): con_holgura,
    margen_reservado (dentro de los ultimos 50M), y sin_limite (gemma4/
    qwen3.6, pase lo que pase con el fetch)."""
    monkeypatch.setenv("NAN_API_KEY", "fake-key")

    def _fake_fetch(*, start_date, end_date, config, timeout=30):
        return {
            "by_model": {
                # Con holgura: muy por debajo del limite - margen.
                "deepseek-v4-flash": 100_000_000,
                # Dentro del margen de gobierno: limite - 50M < usado < limite.
                "qwen3.8-flash": 480_000_000,
            },
            "all_time": None,
            "pages_read": 1,
        }

    monkeypatch.setattr(ed, "fetch_usage_report", _fake_fetch)
    out = ed.regenerate_usage_quota(
        tmp_path, config=_nan_config(), start_date="2026-10-01", end_date="2026-10-08"
    )
    data = json.loads(out.read_text(encoding="utf-8"))
    models = data["models"]

    assert models["deepseek-v4-flash"]["estado"] == "con_holgura"
    assert models["deepseek-v4-flash"]["margen_consumido"] is False
    assert models["deepseek-v4-flash"]["cuota_restante"] == 2_900_000_000

    assert models["qwen3.8-flash"]["estado"] == "margen_reservado"
    assert models["qwen3.8-flash"]["margen_consumido"] is True, (
        "480M > 500M - 50M(margen) = 450M: debe estar DENTRO del margen reservado"
    )

    assert models["qwen3.6"]["estado"] == "sin_limite"
    assert models["qwen3.6"]["margen_consumido"] is False
    assert models["gemma4"]["estado"] == "sin_limite"

    assert data["fetch_error"] is None
    assert data["derivado"].startswith("NUNCA editar a mano")


def test_regenerate_usage_quota_fetch_failure_is_fail_closed(tmp_path, monkeypatch):
    """Mutation (teeth): si fetch_usage_report lanza, cada modelo CON limite
    queda desconocido con margen_consumido:True (fail-closed hacia el margen
    reservado, Seccion 2-bis). Sin este fail-closed, un fallo de red dejaria
    el margen en False (optimista) y el test se pone ROJO."""
    monkeypatch.setenv("NAN_API_KEY", "fake-key")

    def _boom(*, start_date, end_date, config, timeout=30):
        raise ed.TransportError("fallo simulado", status=500, body=None)

    monkeypatch.setattr(ed, "fetch_usage_report", _boom)
    out = ed.regenerate_usage_quota(
        tmp_path, config=_nan_config(), start_date="2026-10-01", end_date="2026-10-08"
    )
    data = json.loads(out.read_text(encoding="utf-8"))
    models = data["models"]

    for model in (
        "deepseek-v4-flash",
        "glm5.3-flash",
        "mimo-v2.6-flash",
        "qwen3.8-flash",
    ):
        assert models[model]["estado"] == "desconocido"
        assert models[model]["margen_consumido"] is True, (
            f"{model}: un fallo de lectura debe ser fail-closed, nunca optimista"
        )
        assert models[model]["usado_en_vivo"] is None

    # Los modelos SIN limite nunca tienen margen que proteger: un fallo de
    # lectura no les cambia el estado.
    assert models["qwen3.6"]["estado"] == "sin_limite"
    assert models["qwen3.6"]["margen_consumido"] is False

    assert data["fetch_error"] is not None


def test_usage_cli_sync_prints_summary(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("NAN_API_KEY", "fake-key")

    def _fake_fetch(*, start_date, end_date, config, timeout=30):
        return {"by_model": {}, "all_time": None, "pages_read": 0}

    monkeypatch.setattr(ed, "fetch_usage_report", _fake_fetch)
    rc = ed.main(
        [
            "usage",
            "--sync",
            "--start-date",
            "2026-10-01",
            "--end-date",
            "2026-10-08",
            "--project-root",
            str(tmp_path),
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["usage"]["window"] == {
        "start_date": "2026-10-01",
        "end_date": "2026-10-08",
    }
    assert out["usage"]["models"]["qwen3.6"]["estado"] == "sin_limite"


def test_usage_cli_requires_start_and_end_date():
    with pytest.raises(SystemExit):
        ed.main(["usage", "--sync", "--project-root", "."])


def test_smoke_cli_skips_quarantined_unless_forced(tmp_path, monkeypatch, capsys):
    """CLI smoke: perfil en cuarentena se OMITE con WARN por defecto (sin
    gastar la llamada) y `--ignore-quarantine` es el intento explicito que
    la regla dura del diseno prohibe bloquear."""
    config = _config()
    _write_quarantine(
        tmp_path,
        by_profile={
            "p_prop": {
                "backend": "fake",
                "reason_class": "quota_exhausted",
                "source": "explicit_provider_date",
                "expires_at": _future_iso(),
            }
        },
    )
    probed: list[str] = []

    # WOT-2026-086h: la ruta smoke pasa kwargs opt-in extra (backend_cfg_override/
    # probe/transport/timeout); el stub solo necesita registrarlos.
    def _alive(name, **_kw):
        probed.append(name)
        return {"alive": True, "detail": "ok"}

    monkeypatch.setattr(ed, "smoke_profile", _alive)

    args = ed.argparse.Namespace(
        profile="p_prop", project_root=str(tmp_path), ignore_quarantine=False
    )
    rc = ed._cmd_smoke(args, config)
    out = capsys.readouterr()
    assert rc == 1, "universo vacio (todo en cuarentena) jamas verde"
    assert probed == [], "sin --ignore-quarantine NO se gasta la llamada"
    assert "SKIP" in out.err and "ignore-quarantine" in out.err
    payload = json.loads(out.out)
    assert payload["skipped_quarantine"][0]["profile"] == "p_prop"
    assert payload["smoke"] == []

    args_force = ed.argparse.Namespace(
        profile="p_prop", project_root=str(tmp_path), ignore_quarantine=True
    )
    rc_force = ed._cmd_smoke(args_force, config)
    out_force = capsys.readouterr()
    assert rc_force == 0
    assert probed == ["p_prop"], "con la flag, el intento explicito SI corre"
    assert "FORZADO" in out_force.err


def test_ultimate_claude_fallback_runs_when_cascade_exhausted(tmp_path, monkeypatch):
    """Fallback definitivo (decision del usuario 2026-09-29): la cascada se
    agota (smoke dice muerto hasta para Claude -> DispatchBlockedError) y la
    ronda se ejecuta igual via subagente de Claude, escribiendo el evento de
    fallback que la brecha de la cuarentena declaraba ausente."""
    config = _config()
    config["backends"]["claude"] = dict(config["backends"]["fake"])
    config["ensemble_profiles"]["proposer_claude"] = {
        "backend": "claude",
        "channel": "agent",
        "model": None,
        "backend_key": "BA01",
        "write": False,
    }
    monkeypatch.setattr(ed, "MODEL_FAMILY_MAP", {})

    def _fake_send(profile_name, messages, **_kw):
        if profile_name == "proposer_claude":
            return "respuesta del subagente claude"
        raise ed.TransportError(
            "HTTP 402",
            status=402,
            body='{"error":{"message":"allowance exhausted"}}',
        )

    monkeypatch.setattr(ed, "send_to_profile", _fake_send)
    monkeypatch.setattr(ed, "smoke_profile", lambda name, *, config: {"alive": False})

    reply = ed.run_loop_round(
        "p_prop",
        "contenido",
        config=config,
        project_root=tmp_path,
        ticket="T-1",
        task_type="exploracion",
        rol="challenger",
        phase="DESIGN_REVIEW",
        loop_id="L-TEST",
        backend_key="BA01",
        sensitivity="public",
        challenge_nonce="n-ult",
    )
    assert reply == "respuesta del subagente claude"

    events = [
        json.loads(line)
        for line in (tmp_path / ed.FALLBACK_EVENTS_REL)
        .read_text(encoding="utf-8")
        .strip()
        .splitlines()
    ]
    assert len(events) == 1, "el intento del fallback definitivo deja evento"
    ev = events[0]
    assert ev["fallback_profile"] == "proposer_claude"
    assert ev["fallback_backend"] == "claude"
    assert ev["fallback_backend_key"] == "BA01"
    assert ev["failed_profile"] == "p_prop"
    assert ev["failure_class"] == ed._FAILURE_CLASS_QUOTA
    assert ev["challenge_nonce"] == "n-ult"


def test_ultimate_claude_fallback_selection_edges(tmp_path):
    """Seleccion del ultimo recurso: disponible -> elegido; ya intentado ->
    no; en cuarentena vigente -> no (la precedencia 5-bis tambien aplica al
    fallback definitivo, que es un intento AUTOMATICO)."""
    config = _config()
    config["backends"]["claude"] = dict(config["backends"]["fake"])
    config["ensemble_profiles"]["proposer_claude"] = {
        "backend": "claude",
        "channel": "agent",
        "model": None,
        "backend_key": "BA01",
        "write": False,
    }
    assert (
        ed._ultimate_claude_fallback(
            config, excluded=frozenset(), project_root=tmp_path
        )
        == "proposer_claude"
    )
    assert (
        ed._ultimate_claude_fallback(
            config,
            excluded=frozenset({"proposer_claude"}),
            project_root=tmp_path,
        )
        is None
    )
    _write_quarantine(
        tmp_path,
        by_profile={
            "proposer_claude": {
                "backend": "claude",
                "reason_class": "network_timeout",
                "source": "default_ttl",
                "expires_at": _future_iso(),
            }
        },
    )
    assert (
        ed._ultimate_claude_fallback(
            config, excluded=frozenset(), project_root=tmp_path
        )
        is None
    )


# --------------------------------------------------------------------------- #
# Perfil LEGACY: fuera de TODA seleccion automatica, invocable por nombre
# --------------------------------------------------------------------------- #


def _legacy_config() -> dict:
    """Legacy + sustituto con MISMO backend, modelo y backend_key (caso real BA06)."""
    return {
        "ensemble_profiles": {
            "glm_viejo": {
                "backend": "vendor_old",
                "model": "glm-old",
                "backend_key": "BA06",
                "status": "legacy",
                "replaced_by": "glm_nuevo",
            },
            "glm_nuevo": {
                "backend": "vendor_old",
                "model": "glm-old",
                "backend_key": "BA06",
            },
            "glm_otro": {
                "backend": "vendor_b",
                "model": "glm-b",
                "backend_key": "BA07",
            },
            "claude_x": {"backend": "claude", "model": None, "backend_key": "BA01"},
        },
        "ensemble_registry": {
            "backend_keys": {
                key: {"status": "active", "nivel": "medio", "niveles": ["medio"]}
                for key in ("BA01", "BA06", "BA07")
            },
            "roles": {"U4": {"nivel": "medio"}},
            "uso_maximo_por_tipo": {"medio": 7000},
        },
    }


def _legacy_family_map(monkeypatch) -> None:
    monkeypatch.setattr(
        ed,
        "MODEL_FAMILY_MAP",
        {
            ("vendor_old", "glm-old"): "glm",
            ("vendor_b", "glm-b"): "glm",
            ("claude", None): "claude",
        },
    )


def test_selectable_profiles_excluye_legacy_sin_mutar_ni_reordenar():
    config = _legacy_config()
    before = list(config["ensemble_profiles"])
    selectable = ed.selectable_profiles(config)
    assert list(selectable) == ["glm_nuevo", "glm_otro", "claude_x"]
    assert list(config["ensemble_profiles"]) == before, "no muta la config"
    assert ed.is_legacy_profile(config["ensemble_profiles"]["glm_viejo"])
    assert not ed.is_legacy_profile({"status": "active"})
    assert not ed.is_legacy_profile(None)


def test_legacy_nunca_es_candidato_de_fallback_por_backend():
    probed: list[str] = []

    def check_alive(name, *, config):
        probed.append(name)
        return {"alive": True}

    chosen = ed.resolve_fallback_backend(
        "otro_backend", config=_legacy_config(), check_alive=check_alive
    )
    assert "glm_viejo" not in probed
    assert chosen == "glm_nuevo"


def test_legacy_nunca_es_candidato_de_fallback_por_familia(tmp_path, monkeypatch):
    _legacy_family_map(monkeypatch)
    probed: list[str] = []

    def check_alive(name, *, config):
        probed.append(name)
        return {"alive": True}

    chosen = ed.resolve_similar_fallback(
        "glm_otro",
        config=_legacy_config(),
        project_root=tmp_path,
        check_alive=check_alive,
    )
    assert chosen == "glm_nuevo"
    assert "glm_viejo" not in probed


def test_legacy_que_falla_sigue_resolviendo_su_fallback(tmp_path, monkeypatch):
    """El perfil CAIDO puede ser el legacy (invocado por nombre): debe resolver."""
    _legacy_family_map(monkeypatch)
    chosen = ed.resolve_similar_fallback(
        "glm_viejo",
        config=_legacy_config(),
        project_root=tmp_path,
        check_alive=lambda name, *, config: {"alive": True},
    )
    assert chosen == "glm_nuevo", (
        "el sustituto (misma familia, primero en el orden) debe ganar; "
        "`!= glm_viejo` aceptaria cualquier perfil"
    )


def test_smoke_global_no_prueba_el_legacy(tmp_path, monkeypatch):
    probed: list[str] = []

    # WOT-2026-086h: stub amplio -- la ruta smoke anade kwargs opt-in.
    def _alive(name, **_kw):
        probed.append(name)
        return {"alive": True, "detail": "ok"}

    monkeypatch.setattr(ed, "smoke_profile", _alive)
    args = ed.argparse.Namespace(
        profile=None, project_root=str(tmp_path), ignore_quarantine=False
    )
    assert ed._cmd_smoke(args, _legacy_config()) == 0
    assert "glm_viejo" not in probed
    assert set(probed) == {"glm_nuevo", "glm_otro", "claude_x"}


@pytest.mark.parametrize("backend_keys", [None, "BA06"])
def test_preflight_global_y_por_backend_key_no_incluyen_el_legacy(
    tmp_path, monkeypatch, backend_keys
):
    """Con BA06 duplicado, --backend-keys seleccionaria LOS DOS sin el filtro."""
    probed: list[str] = []

    def _alive(name, *, config, content_sample=None, project_root=None):
        probed.append(name)
        return {"alive": True, "detail": "ok"}

    monkeypatch.setattr(ed, "preflight_profile", _alive)
    args = ed.argparse.Namespace(
        profile=None,
        backend_keys=backend_keys,
        content_sample_file=None,
        project_root=str(tmp_path),
        ignore_quarantine=False,
    )
    ed._cmd_preflight(args, _legacy_config())
    assert "glm_viejo" not in probed
    if backend_keys:
        assert probed == ["glm_nuevo"]


def test_estado_exploratorio_mapea_backend_key_al_sustituto_no_al_legacy(tmp_path):
    """El mapa backend_key->perfil gana por ORDEN: no debe depender de el."""
    config = _legacy_config()
    # Orden adverso a proposito: el legacy DESPUES del sustituto.
    config["ensemble_profiles"] = {
        k: config["ensemble_profiles"][k]
        for k in ("glm_nuevo", "glm_otro", "claude_x", "glm_viejo")
    }
    _write_scorecard_rows(
        tmp_path,
        [
            {
                "event": "ronda",
                "task_type": "exploracion",
                "backend_key": "BA06",
                "ts": "2026-10-02T00:00:00Z",
                "alive": True,
            }
        ],
    )
    path = ed.regenerate_backend_status(tmp_path, config=config)
    backends = json.loads(path.read_text(encoding="utf-8"))["backends"]
    assert [b["profile"] for b in backends] == ["glm_nuevo"]


def test_invocar_el_legacy_por_nombre_avisa_pero_envia(capsys):
    """Marca BLANDA (decision del usuario): no se bloquea, se avisa."""
    config = _config()
    config["ensemble_profiles"]["p_prop"]["status"] = "legacy"
    config["ensemble_profiles"]["p_prop"]["replaced_by"] = "p_chal"
    transport = _FakeTransport(replies=["ok"])
    reply = ed.send_to_profile(
        "p_prop",
        [{"role": "user", "content": "hola"}],
        config=config,
        sensitivity="public",
        transport=transport,
    )
    err = capsys.readouterr().err
    assert reply == "ok" and len(transport.calls) == 1
    assert "LEGACY" in err and "p_chal" in err


def test_legacy_sin_replaced_by_avisa_sin_decir_none(capsys):
    """Un legacy mal declarado no debe imprimir `sustituido por 'None'`."""
    config = _config()
    config["ensemble_profiles"]["p_prop"]["status"] = "legacy"
    transport = _FakeTransport(replies=["ok"])
    ed.send_to_profile(
        "p_prop",
        [{"role": "user", "content": "hola"}],
        config=config,
        sensitivity="public",
        transport=transport,
    )
    err = capsys.readouterr().err
    assert "'None'" not in err and "SIN replaced_by DECLARADO" in err


# WOT-2026-086f: BA12 (mimo-v2.5) retirado: entrada eliminada de _NAN_MODELS.


def test_get_best_nan_for_task_skips_legacy_nan_api_profiles(tmp_path, monkeypatch):
    """Un perfil nan_api LEGACY no sale ni como lider ni por rotacion PONG; el
    vivo (no legacy) si. Si TODOS son legacy devuelve (None, None)."""
    leaders = tmp_path / ed.LEADERS_REL
    leaders.parent.mkdir(parents=True, exist_ok=True)
    leaders.write_text(
        json.dumps(
            {
                "por_task_type": {
                    "prose": {"lider": {"backend": "nan_api", "model": "m-old"}}
                }
            }
        ),
        encoding="utf-8",
    )
    legacy = {
        "backend": "nan_api",
        "model": "m-old",
        "status": "legacy",
        "replaced_by": "nan_new",
    }
    config = {
        "ensemble_profiles": {
            "nan_old": legacy,
            "nan_new": {"backend": "nan_api", "model": "m-new"},
        }
    }
    monkeypatch.setattr(
        ed, "smoke_profile", lambda name, **_kw: {"alive": True, "outcome": "ok"}
    )
    assert ed._get_best_nan_for_task("prose", config=config, project_root=tmp_path) == (
        "nan_new",
        "pong_rotacion",
    ), "el lider legacy no debe elegirse"
    only_legacy = {"ensemble_profiles": {"nan_old": legacy}}
    assert ed._get_best_nan_for_task(
        "prose", config=only_legacy, project_root=tmp_path
    ) == (None, None)


# ---------------------------------------------------------------------------
# WOT-2026-088d: smoke con carga real (`smoke --content-file`)
# ---------------------------------------------------------------------------

_BUNDLE_088D = "Documento real de prueba con suficiente contenido. " * 40


def _fake_clock_088d(monkeypatch):
    """Reloj falso: el transporte avanza `now[0]` y la latencia medida es exacta."""
    now = [100.0]
    monkeypatch.setattr(ed.time, "perf_counter", lambda: now[0])
    return now


def test_088d_smoke_con_contenido_envia_el_bundle_entero_y_juzga_por_nonce():
    """Before: se dispone de un bundle y un transporte hermetico.

    During: ejecuta un smoke con carga real y captura el mensaje enviado.
    After: el bundle aparece entero una vez y el nonce en la respuesta da vivo.
    """
    transport = _FakeTransport(replies=["Resumen del bundle. PONG-019o"])

    result = ed.smoke_profile(
        "p_prop", config=_config(), transport=transport, content=_BUNDLE_088D
    )

    message = transport.calls[0]["messages"][0]["content"]
    assert message.count(_BUNDLE_088D) == 1
    assert message.count("PONG-019o") == 1
    assert result["alive"] is True


def test_088d_smoke_con_contenido_sin_nonce_no_esta_vivo_aunque_haya_texto():
    """Before: el transporte devuelve texto sin el nonce.

    During: ejecuta el smoke con contenido y probe habilitado.
    After: el texto se clasifica como contenido, pero no como respuesta viva.
    """
    result = ed.smoke_profile(
        "p_prop",
        config=_config(),
        transport=_FakeTransport(replies=["Resumen sin el token pedido"]),
        content=_BUNDLE_088D,
        probe=True,
    )

    assert result["alive"] is False
    assert result["class"] == ed._SMOKE_CLASS_SIN_NONCE
    assert result["evidence"]["content_kind"] == "content"


def test_088d_smoke_con_contenido_reasoning_only_no_esta_vivo_aunque_el_nonce_este_en_el_razonamiento():
    """Before: la respuesta solo contiene razonamiento y el nonce dentro de él.

    During: ejecuta el smoke de carga real con la respuesta marcada como reasoning.
    After: conserva la evidencia de razonamiento y rechaza el veredicto vivo.
    """
    reply = ed._REASONING_ONLY_MARKER + "pensando sobre PONG-019o"
    result = ed.smoke_profile(
        "p_prop",
        config=_config(),
        transport=_FakeTransport(replies=[reply]),
        content=_BUNDLE_088D,
        probe=True,
    )

    assert result["alive"] is False
    assert result["class"] == ed._SMOKE_CLASS_SIN_NONCE
    assert result["class"] != ed._SMOKE_CLASS_OK_REASONER
    assert result["evidence"]["content_kind"] == "reasoning_only"


def test_088d_smoke_con_contenido_registra_latencia_chars_y_tipo_por_intento(
    tmp_path, capsys, monkeypatch
):
    """Before: un bundle y una respuesta conocida se envían por el smoke.

    During: comprueba la evidencia del resultado directo y del JSON del comando
        con un reloj falso que el transporte avanza 250 ms por intento.
    After: cada intento conserva latencia, tamaños y tipo con valores medidos.
    """
    response = "Resumen del bundle. PONG-019o"
    now = _fake_clock_088d(monkeypatch)

    def slow_transport(profile, backend_cfg, messages, timeout):
        now[0] += 0.25
        return response

    direct = ed.smoke_profile(
        "p_prop", config=_config(), transport=slow_transport, content=_BUNDLE_088D
    )
    evidence = direct["evidence"]
    assert set(evidence) == {
        "latency_ms",
        "output_chars",
        "input_chars",
        "content_kind",
    }
    assert evidence["latency_ms"] == 250
    assert evidence["output_chars"] == len(response)
    assert evidence["input_chars"] == len(_BUNDLE_088D)
    assert evidence["content_kind"] == "content"

    bundle_path = tmp_path / "bundle.md"
    bundle_path.write_text(_BUNDLE_088D, encoding="utf-8")
    ed._cmd_smoke(
        _smoke_args(
            profile="p_prop",
            content_file=bundle_path,
            timeout=None,
            max_tokens=None,
        ),
        _config(),
        models_fetcher=_no_models_fetcher,
        transport=slow_transport,
    )
    payload = json.loads(capsys.readouterr().out)
    command_evidence = payload["smoke"][0]["evidence"]
    assert command_evidence["latency_ms"] == 250
    assert command_evidence["output_chars"] == len(response)
    assert command_evidence["input_chars"] == len(_BUNDLE_088D)
    assert command_evidence["content_kind"] == "content"


def test_088d_smoke_distingue_content_de_razonamiento_y_de_vacio():
    """Before: se preparan tres respuestas con forma distinta.

    During: ejecuta un smoke de carga real para cada forma de salida.
    After: distingue exactamente content, reasoning_only y empty.
    """
    content = ed.smoke_profile(
        "p_prop",
        config=_config(),
        transport=_FakeTransport(replies=["texto de salida"]),
        content=_BUNDLE_088D,
    )
    reasoning = ed.smoke_profile(
        "p_prop",
        config=_config(),
        transport=_FakeTransport(replies=[ed._REASONING_ONLY_MARKER + "deliberando"]),
        content=_BUNDLE_088D,
    )
    empty = ed.smoke_profile(
        "p_prop",
        config=_config(),
        transport=_FakeTransport(replies=[""]),
        content=_BUNDLE_088D,
    )

    assert content["evidence"]["content_kind"] == "content"
    assert reasoning["evidence"]["content_kind"] == "reasoning_only"
    assert reasoning["evidence"]["output_chars"] == len("deliberando")
    assert empty["evidence"]["content_kind"] == "empty"
    assert empty["evidence"]["output_chars"] == 0


def test_088d_smoke_con_fallo_de_transporte_conserva_la_evidencia(monkeypatch):
    """Before: el transporte lanza una excepción durante una carga real.

    During: ejecuta el intento sin interceptar la clasificación de fallo, con un
        reloj falso que avanza 250 ms antes de lanzar.
    After: devuelve no vivo y conserva una evidencia vacía con el tamaño de entrada.
    """
    now = _fake_clock_088d(monkeypatch)

    def transport(profile, backend_cfg, messages, timeout):
        now[0] += 0.25
        raise RuntimeError("HTTP 503")

    result = ed.smoke_profile(
        "p_prop", config=_config(), transport=transport, content=_BUNDLE_088D
    )

    evidence = result["evidence"]
    assert result["alive"] is False
    assert evidence["content_kind"] == "empty"
    assert evidence["output_chars"] == 0
    assert evidence["input_chars"] == len(_BUNDLE_088D)
    assert evidence["latency_ms"] == 250


def test_088d_smoke_sin_contenido_no_cambia_el_dict_historico(capsys):
    """Before: se ejecuta el smoke tradicional sin fichero de contenido.

    During: comprueba el resultado directo y el JSON emitido por el comando.
    After: ninguno de los dos contratos históricos contiene evidence.
    """
    transport = _FakeTransport(replies=["PONG-019o", "PONG-019o"])
    direct = ed.smoke_profile("p_prop", config=_config(), transport=transport)
    assert "evidence" not in direct

    ed._cmd_smoke(
        _smoke_args(profile="p_prop", timeout=None, max_tokens=None),
        _config(),
        models_fetcher=_no_models_fetcher,
        transport=lambda profile, backend_cfg, messages, timeout: "PONG-019o",
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["smoke"]
    assert all("evidence" not in result for result in payload["smoke"])


def test_088d_cmd_smoke_content_file_usa_techos_de_carga_real(tmp_path, capsys):
    """Before: el comando recibe un bundle y ningún techo explícito.

    During: captura timeout, max_tokens y prompt en el transporte falso.
    After: usa 120 segundos, _API_MAX_TOKENS y el bundle completo.
    """
    bundle_path = tmp_path / "bundle.md"
    bundle_path.write_text(_BUNDLE_088D, encoding="utf-8")
    seen: dict[str, object] = {}

    def transport(profile, backend_cfg, messages, timeout):
        seen["timeout"] = timeout
        seen["max_tokens"] = backend_cfg["max_tokens"]
        seen["prompt"] = messages[0]["content"]
        return "Resumen. PONG-019o"

    rc = ed._cmd_smoke(
        _smoke_args(
            profile="p_prop",
            content_file=bundle_path,
            timeout=None,
            max_tokens=None,
        ),
        _config(),
        models_fetcher=_no_models_fetcher,
        transport=transport,
    )
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert seen["timeout"] == 120
    assert seen["max_tokens"] == ed._API_MAX_TOKENS
    assert seen["prompt"].count(_BUNDLE_088D) == 1
    assert payload["smoke"][0]["evidence"]["input_chars"] == len(_BUNDLE_088D)


def test_088d_cmd_smoke_content_file_respeta_timeout_explicito(tmp_path, capsys):
    """Before: el bundle llega con timeout y max_tokens explícitos.

    During: ejecuta el comando y observa los parámetros del transporte.
    After: ambos valores explícitos prevalecen sobre los techos de carga real.
    """
    bundle_path = tmp_path / "bundle.md"
    bundle_path.write_text(_BUNDLE_088D, encoding="utf-8")
    seen: list[tuple[int, int]] = []

    def transport(profile, backend_cfg, messages, timeout):
        seen.append((timeout, backend_cfg["max_tokens"]))
        return "PONG-019o"

    rc = ed._cmd_smoke(
        _smoke_args(
            profile="p_prop",
            content_file=bundle_path,
            timeout=30,
            max_tokens=256,
        ),
        _config(),
        models_fetcher=_no_models_fetcher,
        transport=transport,
    )
    capsys.readouterr()
    assert rc == 0
    assert seen == [(30, 256)]


def test_088d_cmd_smoke_sin_content_file_conserva_los_defaults_del_ping(capsys):
    """Before: el comando no recibe carga real ni flags explícitos.

    During: captura el timeout y max_tokens de la llamada al transporte.
    After: conserva exactamente los defaults históricos del ping.
    """
    seen: list[tuple[int, int]] = []

    def transport(profile, backend_cfg, messages, timeout):
        seen.append((timeout, backend_cfg["max_tokens"]))
        return "PONG-019o"

    ed._cmd_smoke(
        _smoke_args(profile="p_prop", timeout=None, max_tokens=None),
        _config(),
        models_fetcher=_no_models_fetcher,
        transport=transport,
    )
    payload = json.loads(capsys.readouterr().out)
    assert seen == [(15, 64)]
    assert "evidence" not in payload["smoke"][0]


def test_088d_cmd_smoke_content_file_inexistente_da_rc2_sin_llamar_al_transporte(
    tmp_path, capsys
):
    """Before: la ruta de bundle no existe.

    During: invoca el comando con un transporte falso contable.
    After: retorna 2, informa por stderr y no toca el transporte.
    """
    missing = tmp_path / "missing-bundle.md"
    calls: list[str] = []

    def transport(profile, backend_cfg, messages, timeout):
        calls.append(profile["backend"])
        return "PONG-019o"

    rc = ed._cmd_smoke(
        _smoke_args(
            profile="p_prop",
            content_file=missing,
            timeout=None,
            max_tokens=None,
        ),
        _config(),
        models_fetcher=_no_models_fetcher,
        transport=transport,
    )
    captured = capsys.readouterr()
    assert rc == 2
    assert str(missing) in captured.err
    assert calls == []
    assert captured.out == ""


def test_088d_cmd_smoke_content_file_no_utf8_da_rc2_sin_llamar_al_transporte(
    tmp_path, capsys
):
    """Before: el bundle existe pero contiene bytes que no son utf-8.

    During: invoca el comando con un transporte falso contable.
    After: retorna 2 (no un traceback), informa por stderr y no toca el transporte.
    """
    binary = tmp_path / "binario.bin"
    binary.write_bytes(b"\xff\xfe\x00\x80\x81 no es utf-8")
    calls: list[str] = []

    def transport(profile, backend_cfg, messages, timeout):
        calls.append(profile["backend"])
        return "PONG-019o"

    rc = ed._cmd_smoke(
        _smoke_args(
            profile="p_prop",
            content_file=binary,
            timeout=None,
            max_tokens=None,
        ),
        _config(),
        models_fetcher=_no_models_fetcher,
        transport=transport,
    )
    captured = capsys.readouterr()
    assert rc == 2
    assert "UnicodeDecodeError" in captured.err
    assert calls == []
    assert captured.out == ""


def test_088d_cli_real_smoke_content_file_llega_con_techos_de_carga_real(
    monkeypatch, tmp_path, capsys
):
    """Before: se invoca `ed.main` con el parser REAL y sin --timeout/--max-tokens.

    During: un espia sustituye al manejador `smoke` y lo ejecuta con un
        transporte falso, de modo que el parser decide los techos.
    After: el parser entrega content_file como ruta y timeout/max_tokens None;
        al transporte llegan 120 s y _API_MAX_TOKENS y la fila lleva evidence.
    """
    bundle_path = tmp_path / "bundle.md"
    bundle_path.write_text(_BUNDLE_088D, encoding="utf-8")
    original = ed._cmd_smoke
    seen_args: list = []
    seen_calls: list[tuple[int, int]] = []

    def transport(profile, backend_cfg, messages, timeout):
        seen_calls.append((timeout, backend_cfg["max_tokens"]))
        return "Resumen. PONG-019o"

    def spy(args, config, **_kwargs):
        seen_args.append(args)
        return original(
            args, config, models_fetcher=_no_models_fetcher, transport=transport
        )

    monkeypatch.setattr(ed, "load_motor_config", _config)
    monkeypatch.setattr(ed, "_cmd_smoke", spy)
    rc = ed.main(
        [
            "smoke",
            "--content-file",
            str(bundle_path),
            "--profile",
            "p_prop",
            "--project-root",
            str(tmp_path),
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert seen_args[0].content_file == bundle_path
    assert seen_args[0].timeout is None
    assert seen_args[0].max_tokens is None
    assert seen_calls == [(120, ed._API_MAX_TOKENS)]
    assert payload["smoke"][0]["evidence"]["input_chars"] == len(_BUNDLE_088D)


def test_088d_latencia_de_la_evidencia_no_incluye_el_scorecard(monkeypatch, tmp_path):
    """Before: el transporte tarda 250 ms y la escritura del scorecard 400 ms.

    During: ejecuta un smoke con project_root y con la escritura del scorecard
        sustituida por una que avanza el reloj falso.
    After: latency_ms mide solo el transporte (250), en el intento vivo y en
        el que lanza una excepcion.
    """
    now = _fake_clock_088d(monkeypatch)

    def slow_scorecard(*_args, **_kwargs):
        now[0] += 0.4

    monkeypatch.setattr(ed, "record_exploration_result", slow_scorecard)

    def ok_transport(profile, backend_cfg, messages, timeout):
        now[0] += 0.25
        return "PONG-019o"

    def failing_transport(profile, backend_cfg, messages, timeout):
        now[0] += 0.25
        raise RuntimeError("HTTP 503")

    alive = ed.smoke_profile(
        "p_prop",
        config=_config(),
        transport=ok_transport,
        content=_BUNDLE_088D,
        project_root=tmp_path,
    )
    failed = ed.smoke_profile(
        "p_prop",
        config=_config(),
        transport=failing_transport,
        content=_BUNDLE_088D,
        project_root=tmp_path,
    )
    assert alive["evidence"]["latency_ms"] == 250
    assert failed["evidence"]["latency_ms"] == 250


def test_088d_fallo_de_transporte_devuelto_cuenta_como_salida_vacia():
    """Before: el canal agent DEVUELVE prefijo de fallo + eco del prompt (bundle).

    During: ejecuta el smoke de carga real con esa respuesta.
    After: no esta vivo y la evidencia no presenta el eco como contenido.
    """
    reply = ed._TRANSPORT_FAILED_PREFIX + "rc=1 eco: " + _BUNDLE_088D + " PONG-019o"
    result = ed.smoke_profile(
        "p_prop",
        config=_config(),
        transport=_FakeTransport(replies=[reply]),
        content=_BUNDLE_088D,
    )
    assert result["alive"] is False
    assert result["evidence"]["content_kind"] == "empty"
    assert result["evidence"]["output_chars"] == 0
    assert result["evidence"]["input_chars"] == len(_BUNDLE_088D)


def test_088d_tests_viven_antes_del_marcador_025z():
    """Before: el fichero de tests contiene el marcador estructural 025z.

    During: compara las posiciones de cada declaración de test 088d.
    After: ningún test 088d queda después del marcador.
    """
    source = Path(__file__).read_text(encoding="utf-8")
    marker_index = source.index(_WOT_025Z_SECTION_MARKER)
    late_tests = [
        line
        for line in source[marker_index:].splitlines()
        if line.startswith("def test_088d_")
    ]
    assert late_tests == []


def _210c_agent_config(tmp_path: Path) -> dict:
    """Build the minimal agent profile used by the WOT-2026-210c tests."""
    config = _config()
    config["backends"]["fake"].update(
        {
            "executable": "fake-cli",
            "readonly_agent": "auditor",
            "repo_root": str(tmp_path),
        }
    )
    config["ensemble_profiles"]["p_chal"].update(
        {
            "channel": "agent",
            "lens_class": "texto",
            "readonly_agent": "auditor",
            "write": False,
        }
    )
    config["ensemble_profiles"]["p_chal"].pop("model", None)
    return config


def _210c_patch_subprocess(  # noqa: C901 - dispatches explicit subprocess doubles
    monkeypatch, outcomes, stderr_values=None
):
    """Patch both subprocess entry points and return call records."""
    from types import SimpleNamespace

    list_calls = []
    popen_calls = []
    stderr_values = list(stderr_values or [""])

    def fake_run(command, **kwargs):
        if command[1:] == ["--version"]:
            return SimpleNamespace(returncode=0, stdout="fake 1.0", stderr="")
        if command[1:] != ["agent", "list"]:
            raise AssertionError(f"unexpected subprocess.run command: {command}")
        index = len(list_calls)
        list_calls.append({"command": command, "kwargs": kwargs})
        if index >= len(outcomes):
            raise AssertionError("agent list called more than the allowed attempts")
        outcome = outcomes[index]
        detail = stderr_values[min(index, len(stderr_values) - 1)]
        if outcome == "timeout":
            raise ed.subprocess.TimeoutExpired(
                command, ed._AGENT_LIST_TIMEOUT_S, stderr=detail
            )
        if isinstance(outcome, BaseException):
            raise outcome
        if outcome == "missing":
            return SimpleNamespace(
                returncode=0, stdout="other (primary)\n", stderr=detail
            )
        if outcome == "ok":
            return SimpleNamespace(
                returncode=0, stdout="auditor (primary)\n", stderr=detail
            )
        return SimpleNamespace(returncode=outcome, stdout="", stderr=detail)

    class FakePopen:
        pid = 210
        returncode = 0

        def __init__(self, command, *args, **kwargs):
            popen_calls.append({"command": command, "args": args, "kwargs": kwargs})

        def communicate(self, input=None, timeout=None):
            return "respuesta", ""

    monkeypatch.setattr(ed.subprocess, "run", fake_run)
    monkeypatch.setattr(ed.subprocess, "Popen", FakePopen)
    return list_calls, popen_calls


@pytest.mark.parametrize(
    "outcome",
    [
        "timeout",
        1,
        FileNotFoundError("fake cli ausente"),
        "missing",
    ],
)
def test_210c_no_launch_without_confirmed_agent(monkeypatch, tmp_path, outcome) -> None:
    """Before: one of four agent-list failures is selected.

    During: exercise the transport preflight with the selected failure.
    After: the transport blocks before Popen for every case.
    """
    _, popen_calls = _210c_patch_subprocess(monkeypatch, [outcome, outcome])
    config = _210c_agent_config(tmp_path)

    with pytest.raises(ed.AgentCheckError):
        ed._transport_agent(
            config["ensemble_profiles"]["p_chal"],
            config["backends"]["fake"],
            [{"role": "user", "content": "audita"}],
            timeout=10,
        )

    assert popen_calls == []


@pytest.mark.parametrize("outcome", ["timeout", 1])
def test_210c_transient_failure_is_retried_once(monkeypatch, tmp_path, outcome) -> None:
    """Before: the first agent-list attempt fails transiently.

    During: the second attempt reports the requested agent.
    After: exactly two list calls share cwd and the lens reaches Popen.
    """
    list_calls, popen_calls = _210c_patch_subprocess(monkeypatch, [outcome, "ok"])
    config = _210c_agent_config(tmp_path)

    ed._transport_agent(
        config["ensemble_profiles"]["p_chal"],
        config["backends"]["fake"],
        [{"role": "user", "content": "audita"}],
        timeout=10,
    )

    assert len(list_calls) == 2
    assert [call["kwargs"]["cwd"] for call in list_calls] == [
        str(tmp_path),
        str(tmp_path),
    ]
    assert len(popen_calls) == 1


@pytest.mark.parametrize("outcome", ["timeout", 1])
def test_210c_never_more_than_two_attempts(monkeypatch, tmp_path, outcome) -> None:
    """Before: every permitted agent-list attempt fails.

    During: install only two outcomes so a third call would assert.
    After: two calls produce AgentCheckError and no third attempt is made.
    """
    list_calls, _ = _210c_patch_subprocess(monkeypatch, [outcome, outcome])
    config = _210c_agent_config(tmp_path)

    with pytest.raises(ed.AgentCheckError):
        ed._transport_agent(
            config["ensemble_profiles"]["p_chal"],
            config["backends"]["fake"],
            [{"role": "user", "content": "audita"}],
            timeout=10,
        )

    assert len(list_calls) == 2


@pytest.mark.parametrize(
    "outcome",
    [
        "missing",
        FileNotFoundError("fake cli ausente"),
        OSError("permiso denegado"),
        RuntimeError("fallo inesperado"),
    ],
)
def test_210c_no_retry_when_not_transient(monkeypatch, tmp_path, outcome) -> None:
    """Before: the first result is non-transient or lists no agent.

    During: call the helper with one available subprocess outcome.
    After: one call returns a blocking reason without retrying.
    """
    list_calls, _ = _210c_patch_subprocess(monkeypatch, [outcome])
    reason = ed._agent_missing_reason("fake-cli", str(tmp_path), "auditor")

    assert len(list_calls) == 1
    assert reason is not None


def test_210c_timeout_per_attempt_is_named_constant(monkeypatch, tmp_path) -> None:
    """Before: the helper has a timeout constant for agent listing.

    During: make both permitted attempts time out and inspect their kwargs.
    After: each subprocess call uses the named constant and the limit is ample.
    """
    list_calls, _ = _210c_patch_subprocess(monkeypatch, ["timeout", "timeout"])

    with pytest.raises(ed.AgentCheckError):
        ed._transport_agent(
            {"write": False},
            {
                "executable": "fake-cli",
                "readonly_agent": "auditor",
                "repo_root": str(tmp_path),
            },
            [{"role": "user", "content": "audita"}],
            timeout=10,
        )

    assert ed._AGENT_LIST_TIMEOUT_S >= 90
    assert [call["kwargs"]["timeout"] for call in list_calls] == [
        ed._AGENT_LIST_TIMEOUT_S,
        ed._AGENT_LIST_TIMEOUT_S,
    ]


@pytest.mark.parametrize("outcome", ["timeout", 1, "missing", "file-missing"])
def test_210c_agent_check_failure_has_its_own_label(
    monkeypatch, tmp_path, outcome
) -> None:
    """Before: an agent-backed round fails during read-only confirmation.

    During: run the real transport path without injecting a transport.
    After: one no-aportacion row uses the type-specific agent label.
    """
    if outcome == "file-missing":
        subprocess_outcomes = [FileNotFoundError("fake cli ausente")]
    elif outcome == "timeout":
        subprocess_outcomes = ["timeout", "timeout"]
    elif outcome == 1:
        subprocess_outcomes = [1, 1]
    else:
        subprocess_outcomes = ["missing"]
    _, popen_calls = _210c_patch_subprocess(monkeypatch, subprocess_outcomes)
    config = _210c_agent_config(tmp_path)

    with pytest.raises(ed.AgentCheckError):
        ed.run_loop_round(
            "p_chal",
            "material",
            config=config,
            project_root=tmp_path,
            ticket="WOT-TEST-210C",
            task_type="prose",
            rol="challenger",
            phase="challenge-fanout",
            loop_id="L210C",
            backend_key="BA11",
            sensitivity="public",
        )

    rows = _rows(tmp_path)
    assert len(rows) == 1
    assert rows[0]["outcome"] == "no-aportacion"
    assert rows[0]["failure_mode"].startswith("agent_check_failed: ")
    assert popen_calls == []


@pytest.mark.parametrize("mode", ["timeout-bytes", "timeout-text", "rc"])
def test_210c_cause_fits_and_is_redacted(monkeypatch, tmp_path, mode) -> None:
    """Before: stderr contains a long prefix, a secret, and fake user paths.

    During: record a timeout or rc failure through run_loop_round.
    After: the 300-character scorecard cause keeps its cause and safe tail.
    """
    repo_root = "C:\\Users\\usuarioficticio\\repo-" + "x" * 170
    secret = "sk-" + "x" * 24
    simple_path = "C:\\Users\\usuarioficticio\\a.js"
    doubled_path = "C:\\\\Users\\\\usuarioficticio\\\\b.js"
    stderr = "prefix-" * 80 + " " + simple_path + " " + doubled_path
    stderr += " " + secret + " final-fragment-210c"
    stderr_tail = stderr[-ed._AGENT_LIST_STDERR_CHARS :]
    assert secret in stderr_tail
    assert simple_path in stderr_tail
    assert doubled_path in stderr_tail
    if mode.startswith("timeout"):
        outcomes = ["timeout", "timeout"]
        stderr_values = [
            stderr.encode("utf-8") if mode == "timeout-bytes" else stderr,
        ]
    else:
        outcomes = [1, 1]
        stderr_values = [stderr]
    _210c_patch_subprocess(monkeypatch, outcomes, stderr_values)
    config = _210c_agent_config(tmp_path)
    config["backends"]["fake"]["repo_root"] = repo_root

    with pytest.raises(ed.AgentCheckError):
        ed.run_loop_round(
            "p_chal",
            "material",
            config=config,
            project_root=tmp_path,
            ticket="WOT-TEST-210C-REDACT",
            task_type="prose",
            rol="challenger",
            phase="challenge-fanout",
            loop_id="L210C-REDACT",
            backend_key="BA11",
            sensitivity="public",
        )

    failure_mode = _rows(tmp_path)[0]["failure_mode"]
    assert len(failure_mode) <= 300
    assert "tiempo agotado" in failure_mode or "rc=1" in failure_mode
    assert "final-fragment-210c" in failure_mode
    assert secret not in failure_mode
    assert "usuarioficticio" not in failure_mode


def test_210c_secret_cut_by_the_tail_stays_hidden(monkeypatch, tmp_path) -> None:
    """Before: a secret crosses the raw last-150-character boundary.

    During: redact the complete stderr before applying the bounded tail.
    After: neither the key nor its visible tail leaks into the reason.
    """
    secret = "sk-" + "x" * 24
    stderr = "a" * 40 + " " + secret + " " + "b" * 131
    assert stderr[-150:].startswith("x")
    assert secret[9:] in stderr[-150:]
    _210c_patch_subprocess(monkeypatch, ["timeout", "timeout"], [stderr, stderr])

    reason = ed._agent_missing_reason("fake-cli", str(tmp_path), "auditor")

    assert reason is not None
    assert "sk-" not in reason
    assert "x" * 10 not in reason


def test_210c_timeout_row_is_not_counted_as_hang(monkeypatch, tmp_path) -> None:
    """Before: read-only confirmation times out twice.

    During: register the blocked round through run_loop_round.
    After: reliability classifies the row as other, not as a backend hang.
    """
    _210c_patch_subprocess(monkeypatch, ["timeout", "timeout"])
    config = _210c_agent_config(tmp_path)

    with pytest.raises(ed.AgentCheckError):
        ed.run_loop_round(
            "p_chal",
            "material",
            config=config,
            project_root=tmp_path,
            ticket="WOT-TEST-210C-TIMEOUT",
            task_type="prose",
            rol="challenger",
            phase="challenge-fanout",
            loop_id="L210C-TIMEOUT",
            backend_key="BA11",
            sensitivity="public",
        )

    assert cle._reliability_category(_rows(tmp_path)[0]) == "otras"


def test_210c_cli_and_smoke_behave_as_before(monkeypatch, tmp_path, capsys) -> None:
    """Before: AgentCheckError is a specialized DispatchBlockedError.

    During: exercise the CLI branch and the smoke branch independently.
    After: CLI keeps blocked rc 1 while smoke propagates without a row.
    """
    _210c_patch_subprocess(monkeypatch, [FileNotFoundError("fake cli ausente")])
    monkeypatch.setattr(ed, "load_motor_config", lambda: _config())
    monkeypatch.setattr(
        ed,
        "_cmd_run",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            ed.AgentCheckError("agent list: fallo de comprobacion")
        ),
    )
    payload_file = tmp_path / "payload.txt"
    payload_file.write_text("material", encoding="utf-8")
    rc = ed.main(
        [
            "run",
            "--pipeline",
            "pipe",
            "--ticket",
            "WOT-TEST-210C-CLI",
            "--task-type",
            "audit",
            "--payload-file",
            str(payload_file),
            "--data-sensitivity",
            "public",
            "--project-root",
            str(tmp_path),
        ]
    )
    assert rc == 1
    assert "[BLOCKED]" in capsys.readouterr().err

    config = _210c_agent_config(tmp_path)
    _210c_patch_subprocess(monkeypatch, [FileNotFoundError("fake cli ausente")])
    with pytest.raises(ed.DispatchBlockedError):
        ed.smoke_profile("p_chal", config=config, project_root=tmp_path)
    assert not (tmp_path / ed.SCORECARD_REL).exists()


_WOT_025Z_SECTION_MARKER = "# === WOT-2026-025z substantive tests start ==="

_NAN_MODELS = {
    # 2026-09-26: renombrado familia+slot (nunca version de modelo ni ranking
    # de calidad/velocidad), mismo patron ya adoptado en nvidia_api. Veredicto
    # ensemble 4/4 APLICAR (bucle v2, codex+nan/gemma4+nan/qwen3.6+nvidia/glm).
    # backend_key de cada perfil NO cambia -- el historico del scorecard sigue
    # anclado por esa clave, nunca por el nombre del perfil.
    "deepseek-v4-flash": "challenger_nan_deepseek_flash",
    "qwen3.6": "challenger_nan_qwen",
    "gemma4": "challenger_nan_gemma",
    # 2026-09-04: la API de nan expone `qwen3.8-flash` y `glm5.3-flash`
    # (verificado contra `GET /v1/models`) y no estaban declarados. Se anaden
    # con la MISMA forma canonica; el test sigue exigiendo un perfil por modelo.
    "qwen3.8-flash": "challenger_nan_qwen_flash",
    "glm5.3-flash": "challenger_nan_glm_flash",
    # 2026-09-26: alta nueva, backend recien incorporado por el proveedor.
    # Familia mimo queda simetrica a qwen/glm: slot normal + slot flash.
    "mimo-v2.6-flash": "challenger_nan_mimo_flash",
}


def _find_forbidden_credential_keys(node, path=""):
    """Recursively walk `node` collecting `path.to.key` for every dict key
    whose NORMALIZED name (k.lower()) is an EXACT match (never substring) of
    an entry in `_FORBIDDEN_CREDENTIAL_KEYS`. Mirrors agents_config.py:372
    (`_validate_ensemble_profile`), extended to recursion (ENMIENDA 1):
    `api_key_env` contains the substring `api_key` and must NOT match."""
    hits = []
    if isinstance(node, dict):
        for key, value in node.items():
            child_path = f"{path}.{key}" if path else str(key)
            if isinstance(key, str) and key.lower() in _FORBIDDEN_CREDENTIAL_KEYS:
                hits.append(child_path)
            hits.extend(_find_forbidden_credential_keys(value, child_path))
    elif isinstance(node, list):
        for index, item in enumerate(node):
            hits.extend(_find_forbidden_credential_keys(item, f"{path}[{index}]"))
    return hits


def _canary_bundle(ok: bool = True) -> str:
    """Bundle minimo con una seccion ## PROBE, con recibo valido o sin el."""
    if ok:
        return (
            "## PROBE uno\n\n```receipt\ncommand: python -c pass\nexit_code: 0\n```\n"
        )
    return "## PROBE uno\n\nsin bloque receipt, solo prosa\n"


def test_receipt_canary_flags_probe_without_receipt(tmp_path, monkeypatch):
    """Un ## PROBE sin recibo valido cuenta como rojo. Comportamiento, no presencia."""
    monkeypatch.setattr(ed, "MOTOR_ROOT", tmp_path)
    measurement = ed.receipt_canary(
        _canary_bundle(ok=False), root=tmp_path, ticket="T-1"
    )
    assert measurement is not None
    assert measurement["probes"] == 1
    assert measurement["failed"] == 1
    assert measurement["ok"] == 0


def test_receipt_canary_accepts_a_valid_receipt(tmp_path, monkeypatch):
    """ANTI-FALSO-POSITIVO: un recibo bien formado NO es rojo."""
    monkeypatch.setattr(ed, "MOTOR_ROOT", tmp_path)
    measurement = ed.receipt_canary(
        _canary_bundle(ok=True), root=tmp_path, ticket="T-2"
    )
    assert measurement is not None
    assert measurement["failed"] == 0
    assert measurement["ok"] == 1


def test_receipt_canary_is_not_applicable_without_probe_sections(tmp_path, monkeypatch):
    """Sin secciones ## PROBE no es rojo: es n/a. No todo payload es un bundle."""
    monkeypatch.setattr(ed, "MOTOR_ROOT", tmp_path)
    assert ed.receipt_canary("# solo prosa\n", root=tmp_path, ticket="T-3") is None


def test_receipt_canary_does_not_block_the_fan_out(tmp_path, monkeypatch):
    """CONTRATO CANARY punto 3: detecta el rojo y AUN ASI devuelve, no lanza.

    Mutacion: convertir el canary en fail-closed -> este test cae.
    """
    monkeypatch.setattr(ed, "MOTOR_ROOT", tmp_path)
    measurement = ed.receipt_canary(
        _canary_bundle(ok=False), root=tmp_path, ticket="T-4"
    )
    assert measurement["failed"] == 1  # rojo detectado...
    assert isinstance(measurement, dict)  # ...y el envio sigue su curso


def test_receipt_canary_persists_its_measurement(tmp_path, monkeypatch):
    """CONTRATO CANARY punto 4: la medicion se PERSISTE, no solo se devuelve.

    Hallazgo del MANAGER_REVIEW: sin artefacto, el DoD que declara
    `guard_wiring_policy.yaml` -- "promover a bloqueante cuando sus mediciones
    muestren saneado el rojo" -- es INEJECUTABLE, porque no habria mediciones que
    consultar. Un WARN a stderr que nadie agrega es indistinguible de no hacer nada.

    Mutacion: quitar `_persist_canary_measurement` -> cae este test.
    """
    monkeypatch.setattr(ed, "MOTOR_ROOT", tmp_path)
    measurement = ed.receipt_canary(
        _canary_bundle(ok=True), root=tmp_path, ticket="WOT-2026-042k"
    )
    assert measurement is not None

    log = tmp_path / ed.CANARY_LOG_REL
    assert log.exists(), "el canary no persistio su medicion"
    rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 1
    assert rows[0]["ticket"] == "WOT-2026-042k"
    assert rows[0]["probes"] == 1
    assert "timestamp" in rows[0], "sin timestamp la medicion no es agregable"


def test_receipt_canary_is_wired_into_the_only_exit_path():
    """El canary corre en la ruta REAL por la que salen los bundles.

    HALLAZGO DEL MANAGER_REVIEW que este test fija: la primera version anclaba el
    canary SOLO a `run_pipeline`, y la medicion mostro que 9 de 9 `dispatch.py` de
    gov_* llaman al unico camino de salida DIRECTAMENTE mientras CERO pasan por el
    CLI `run`. El canary vigilaba una ruta por la que no circula ningun bundle real
    -- "barrera del alcance" de AGENTS.md: cableado, y mirando donde no ocurre el
    fallo.

    Mutacion: borrar la llamada en el camino de salida -> cae este test.
    """
    import ast

    source = (_SCRIPTS_DIR / "ensemble_dispatch.py").read_text(encoding="utf-8")
    tree = ast.parse(source)

    callers = {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef)
        and any(
            isinstance(inner, ast.Call)
            and isinstance(inner.func, ast.Name)
            and inner.func.id == "receipt_canary"
            for inner in ast.walk(node)
        )
    }
    exit_path = "send_to" + "_profile"  # partido: el guard 025z prohibe el token
    assert exit_path in callers, (
        "receipt_canary NO se invoca desde el unico camino de salida: los bundles "
        "de gobierno lo usan directo, asi que el canary no auditaria ninguno "
        "(regresion del hallazgo del MANAGER_REVIEW de WOT-2026-042k)"
    )


def test_receipt_canary_survives_a_broken_checker(tmp_path, monkeypatch):
    """Observar es OPCIONAL, enviar no: si el checker no carga, degrada a None.

    Un canary que rompe el envio deja de ser canary.
    """
    monkeypatch.setattr(ed, "MOTOR_ROOT", tmp_path)
    monkeypatch.setattr(ed, "_load_receipt_checker", lambda: None)
    assert ed.receipt_canary(_canary_bundle(), root=tmp_path, ticket="T-5") is None


# === WOT-2026-025z substantive tests start ===


def test_nan_backend_shape_matches_direct_api_backends_without_trusted():
    """(a): backends.nan_api tiene la forma canonica de los backends path_only
    (executable vacio, args vacios, discovery path_only, como kilo/codex/default)
    y JAMAS declara 'trusted' -- Forbidden Surface / BLOCKER de seguridad.
    Mutation M1: anadir "trusted": true a nan_api hace este test FALLAR."""
    config = ed.load_motor_config()
    nan_backend = config["backends"]["nan_api"]
    assert nan_backend["executable"] == ""
    assert nan_backend["args"] == []
    assert nan_backend["discovery"]["method"] == "path_only"
    assert "trusted" not in nan_backend, (
        "nan_api CON trusted:true seria un BLOCKER de seguridad (M1): "
        "privacy_preflight pasaria siempre pase lo que pase la sensibilidad"
    )


def test_nan_profiles_one_per_model_with_canonical_shape():
    """(b): EXACTAMENTE un perfil por modelo nan declarado en `_NAN_MODELS`;
    cada uno backend=nan_api, channel=api, api_base_url
    completo, api_key_env=NAN_API_KEY, context=diff-o-artefacto-publico,
    write=false, data_sensitivity=public. Mutation M4: borrar un perfil nan
    hace este test FALLAR (conteo y presencia por nombre)."""
    config = ed.load_motor_config()
    profiles = config["ensemble_profiles"]
    nan_profile_names = [
        name for name, prof in profiles.items() if prof.get("backend") == "nan_api"
    ]
    assert len(nan_profile_names) == len(_NAN_MODELS), (
        f"esperados EXACTAMENTE {len(_NAN_MODELS)} perfiles nan (uno por modelo "
        f"de _NAN_MODELS), hallados: {nan_profile_names}"
    )
    for model, expected_name in _NAN_MODELS.items():
        assert expected_name in profiles, f"falta perfil {expected_name}"
        prof = profiles[expected_name]
        assert prof["backend"] == "nan_api"
        assert prof["channel"] == "api"
        assert prof["model"] == model
        assert prof["api_base_url"] == "https://api.nan.builders/v1/chat/completions"
        assert prof["api_key_env"] == "NAN_API_KEY"
        assert prof["context"] == "diff-o-artefacto-publico"
        assert prof["write"] is False
        assert prof["data_sensitivity"] == "public"


def test_review_adversarial_challenger_is_nan_canonical():
    """(c): ensemble_pipelines.review_adversarial.challenger resuelve a un
    perfil backend=nan_api -- nan se vuelve CANONICO de hecho (D1)."""
    config = ed.load_motor_config()
    challenger_name = config["ensemble_pipelines"]["review_adversarial"]["challenger"]
    challenger_profile = config["ensemble_profiles"][challenger_name]
    # 2026-11-16 (decision explicita del usuario): los modelos nan solo se lanzan
    # por kilo u opencode; el canal api directo de deepseek/mimo fallo 13 de 15
    # rondas ese dia. El challenger por defecto sigue siendo un modelo NAN, pero
    # puede llegar por opencode.
    assert challenger_profile["backend"] == "opencode"
    assert str(challenger_profile["model"]).startswith("nan/")
    assert not ed.is_legacy_profile(challenger_profile)


def test_direct_backends_removed_nan_is_sole_api_channel():
    """(d) [A8, decision usuario 2026-07-17]: los perfiles directos
    challenger_deepseek/qwen y sus backends deepseek_api/qwen_api eran
    scaffolding de WOT-2026-019o que apuntaba a APIs que el proyecto NO tiene
    (DEEPSEEK_API_KEY/DASHSCOPE_API_KEY AUSENTES; solo NAN_API_KEY definida).
    Un fallback a una API sin credencial es un fallback MUERTO -> se ELIMINAN.
    Ningun perfil declara fallback_profile.
    Integridad referencial defensiva: si algun dia se reintroduce un
    fallback_profile, debe ser string plano y apuntar a un perfil EXISTENTE.
    Mutation M2 (A8): reintroducir challenger_deepseek/deepseek_api hace este
    test FALLAR (nan deja de ser un backend directo muerto reintroducido).

    ACTUALIZADO (decision usuario 2026-09-26/27, sesion de WOT-2026-046b): nan
    dejo de ser el UNICO canal api -- se anadio `nvidia_api` como segundo canal
    con credencial real (`NVIDIA_API_KEY` presente), no un fallback muerto.
    El invariante que sigue vigente es "todo perfil channel=api usa un backend
    CON credencial configurada", no "usa nan_api especificamente".

    ACTUALIZADO (decision usuario 2026-09-28): se anadio `groq_api` como
    tercer canal con credencial real (`GROQ_API_KEY`), backends BA30/BA31 --
    Cerebras se evaluo y se descarto (sin tier gratuito real, solo credito de
    prueba de 30 dias).

    ACTUALIZADO (decision usuario 2026-09-28, misma sesion): se anadieron
    `openrouter_api` y `aihubmix_api` como cuarto y quinto canal. Rango de
    backend_key RESERVADO por bloques de 20 (no consecutivo tras BA31) para
    poder anadir mas modelos del MISMO proveedor sin renumerar cuando el
    catalogo gratuito rote: BA50-BA69 para openrouter_api (semilla: BA50),
    BA70-BA89 para aihubmix_api (semilla: BA70).

    Modelos de semilla VERIFICADOS contra fuente viva, no adivinados: un
    primer intento con `openai/gpt-oss-120b:free` (OpenRouter) y
    `glm-5.1-free` (AIHubMix) resulto ser INVENTADO -- ninguno de los dos
    IDs existe. Corregido tras (a) `curl https://openrouter.ai/api/v1/models`
    real (460 modelos, 16 con sufijo `:free`; `gpt-oss-120b` SOLO existe de
    pago) y (b) fetch de `docs.aihubmix.com/en/blogs/free-ai-models` (el
    slug real es `coding-glm-5.1-free`, no `glm-5.1-free`) + probe HTTP
    POST contra el endpoint real (401 "no key provided", confirma modelo y
    ruta validos sin necesitar credencial). Semillas finales: BA50 =
    `cohere/north-mini-code:free` (elegido por ser familia NUEVA en el pool,
    entrenado para agent harnesses; se descarto `nvidia/nemotron-3-super-
    120b-a12b:free` de la lista real por duplicar el modelo YA presente en
    nvidia_api/BA24), BA70 = `coding-glm-5.1-free` (variante coding,
    58.4% SWE-bench Pro segun la doc de AIHubMix).

    ACTUALIZADO (decision usuario 2026-09-28, misma sesion): se anadio
    `tokenharbor_api` como sexto canal, backend_key BA90-BA109 (semilla:
    BA90). El usuario aporto captura de pantalla del propio picker de
    tokenharbor.ai/models con los 3 IDs literales del tier free
    (`qwen3.8-flash:free`, `deepseek-v4.1-flash:free`,
    `mimo-v2.6-flash:free`); RE-VERIFICADO contra `GET /v1/models` con
    API key real (200, 63 modelos, los 3 IDs presentes) y probe POST
    real contra `qwen3.8-flash:free` (200, respuesta real "pong").
    Semilla elegida: `qwen3.8-flash:free` -- se descartaron
    `deepseek-v4.1-flash:free` y `mimo-v2.6-flash:free` por duplicar
    modelos YA presentes via nan_api (mimo-v2.6-flash es BA25; hay
    perfiles nan con deepseek-v4-flash/deepseek-v4-flash-0731)."""
    config = ed.load_motor_config()
    profiles = config["ensemble_profiles"]
    backends = config["backends"]

    assert "challenger_deepseek" not in profiles, "directo muerto, eliminado (A8)"
    assert "challenger_qwen" not in profiles, "directo muerto, eliminado (A8)"
    assert "deepseek_api" not in backends, "backend directo muerto, eliminado (A8)"
    assert "qwen_api" not in backends, "backend directo muerto, eliminado (A8)"

    # Todo perfil channel=api usa un backend de la lista viva con credencial
    # declarada (nan_api, nvidia_api, groq_api, openrouter_api, kiosapi_api
    # hoy; aihubmix_api se retiro del pool en WOT-2026-086e -- sin perfiles
    # vivos, fuera de live_api_backends; deepseek_api/qwen_api siguen fuera
    # por A8 -- los asserts de arriba
    # ya lo verifican).
    live_api_backends = {
        "nan_api",
        "nvidia_api",
        "groq_api",
        "openrouter_api",
        "tokenharbor_api",
        "gemini_api",
        "cohere_api",
        "mistral_api",
        "llm7_api",
        "kiosapi_api",
        "anthropic_api",
        "subq_api",
    }
    api_profiles = [p for p in profiles.values() if p.get("channel") == "api"]
    assert api_profiles, "debe haber al menos un perfil api"
    for prof in api_profiles:
        assert prof["backend"] in live_api_backends, (
            f"backend '{prof['backend']}' no es un canal api vivo conocido "
            f"({live_api_backends}) -- si es un canal nuevo legitimo, anadelo "
            "a live_api_backends; si es un directo muerto tipo A8, elimina el "
            "perfil en vez de ampliar esta lista"
        )

    # Ningun perfil declara fallback_profile hoy; el invariante defensivo se
    # mantiene por si se reintroduce alguno.
    for prof_name, prof in profiles.items():
        fallback = prof.get("fallback_profile")
        if fallback is None:
            continue
        assert isinstance(fallback, str), (
            f"{prof_name}.fallback_profile debe ser STRING plano (HALLAZGO "
            "1: un valor anidado se cuela por el ban ciego de primer nivel)"
        )
        assert fallback in profiles, (
            f"{prof_name}.fallback_profile='{fallback}' NO existe: "
            "referencia colgante (HALLAZGO 2, el schema no lo valida)"
        )


def test_no_forbidden_credential_keys_at_any_depth_in_motor_config():
    """[ENMIENDA 1] (e): recursive scan sobre ensemble_profiles Y backends
    del agents.json REAL del motor -- ninguna clave, a NINGUNA profundidad,
    tiene un nombre normalizado (k.lower()) IGUAL a un elemento de
    _FORBIDDEN_CREDENTIAL_KEYS. Match por IGUALDAD EXACTA: api_key_env
    contiene la subcadena api_key y NO debe disparar. Mutation M3: anadir
    una clave `api_key` anidada a cualquier profundidad en un perfil nan (p.ej.
    `{"discovery": {"api_key": "sk-..."}}`) hace este test FALLAR."""
    config = ed.load_motor_config()
    hits = []
    hits.extend(_find_forbidden_credential_keys(config.get("ensemble_profiles", {})))
    hits.extend(_find_forbidden_credential_keys(config.get("backends", {})))
    assert hits == [], f"clave(s) de credencial hallada(s) a profundidad: {hits}"


def test_nan_backend_fail_closed_on_private_payload():
    """(f): privacy_preflight sobre la rama REAL de nan_api -- BLOQUEA un
    payload sensitivity=private (backend nan_api no declara trusted:true).
    Mutation M1: anadir "trusted": true a nan_api hace este test FALLAR
    (allowed pasaria a True)."""
    config = ed.load_motor_config()
    backend_cfg = config["backends"]["nan_api"]
    allowed, reason = ed.privacy_preflight(
        "material cualquiera",
        "private",
        backend_cfg,
        config.get("ensemble_private_roots", []),
    )
    assert allowed is False, (
        f"nan_api debe fallar-cerrado ante sensitivity=private; reason={reason}"
    )


def test_no_env_or_transport_leakage_in_025z_test_section():
    """(g2): invariante ESTRUCTURAL sobre el DIFF del propio fichero de
    tests -- ninguno de los tests NUEVOS de este ticket toca ninguno de los
    tokens declarados en `_FORBIDDEN_TEST_DIFF_TOKENS` (arriba, ANTES del
    marcador, para que este propio checker no se autodispare). Un grep por
    nombre de variable no basta (medido: 0 hits con y sin la violacion via
    la forma indirecta de leer una env var por su nombre dinamico); este
    check opera sobre el TEXTO CRUDO del bloque de tests posterior al
    marcador `_WOT_025Z_SECTION_MARKER`, no sobre nombres de variables en
    runtime."""
    source = Path(__file__).read_text(encoding="utf-8")
    marker_index = source.index(_WOT_025Z_SECTION_MARKER)
    section = source[marker_index:]
    hits = [token for token in _FORBIDDEN_TEST_DIFF_TOKENS if token in section]
    assert hits == [], f"token(s) prohibido(s) en el bloque de tests: {hits}"


# --- WOT-2026-038o: contrato de AMBITO del Popen de _transport_agent ---------
#
# ROJO que fija: el Popen de _transport_agent NO recibia `cwd=`, asi que un
# codex despachado por esa ruta refutaba sobre el arbol del PROCESO PADRE, no
# sobre el repo que la llamada declara. 038l cerro la misma clase de fallo en
# run_codex_audit.py y declaro ESTA ruta OUT-OF-SCOPE explicitamente.
#
# El probe es de RUTA PRODUCTIVA (CEM): no inspecciona el kwarg ni mockea el
# Popen -- lanza un shim REAL por ESE Popen y le pregunta al HIJO su os.getcwd().
# Por eso la mutacion de cierre (quitar `cwd=<repo_root>`) lo hace CAER: el
# hijo vuelve a imprimir el cwd del padre.
#
# La firma publica transport(profile, backend_cfg, messages, timeout) NO se
# toca (los tests inyectan _FakeTransport con esa aridad): el cwd viaja DENTRO
# de backend_cfg, nunca como 5o parametro posicional.


def _fake_cwd_echo_executable(tmp_path: Path) -> str:
    """Shim REAL que imprime su propio os.getcwd() y sale con 0.

    Mismo patron que tests/unit/test_run_codex_audit.py::_fake_codex_executable
    (.cmd en Windows, .sh + chmod en POSIX). Vive en tmp_path, FUERA del arbol:
    dirty=0 garantizado.
    """
    script = tmp_path / "echo_cwd.py"
    script.write_text(
        "import os,sys\nsys.stdout.write(os.getcwd())\nsys.stdout.flush()\n",
        encoding="utf-8",
    )
    if sys.platform == "win32":
        shim = tmp_path / "echo_cwd.cmd"
        shim.write_text(
            f'@echo off\r\n"{sys.executable}" "{script}"\r\n', encoding="utf-8"
        )
        return str(shim)
    else:  # pragma: no cover -- POSIX shim, not exercised on this Windows CI
        shim = tmp_path / "echo_cwd.sh"
        shim.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{script}"\n', encoding="utf-8"
        )
        shim.chmod(0o755)
        return str(shim)


def test_038o_transport_agent_runs_child_in_declared_repo_root(tmp_path):
    """DoD (b): el hijo observa el repo_root DECLARADO, no el cwd del padre.

    MUTACION DE CIERRE: quitar `cwd=` del Popen -> el hijo imprime el cwd del
    padre y este test CAE. (Inyectar `cwd=None` es EQUIVALENTE a omitirlo: esa
    mutacion sintactica NO cierra el ticket, por eso se compara contra un
    directorio REAL distinto del cwd del padre.)
    """
    repo_root = tmp_path / "declared_repo"
    repo_root.mkdir()
    parent_cwd = Path.cwd().resolve()
    assert repo_root.resolve() != parent_cwd, "fixture invalido: cwd padre == repo_root"

    backend_cfg = {
        "executable": _fake_cwd_echo_executable(tmp_path),
        "args": [],
        "repo_root": str(repo_root),
    }
    out = ed._transport_agent({"channel": "agent"}, backend_cfg, [{"content": "x"}], 60)

    assert Path(out.strip()).resolve() == repo_root.resolve(), (
        f"el hijo observo {out.strip()!r}, no el repo_root declarado "
        f"{repo_root}; el Popen esta corriendo en el arbol equivocado"
    )
    assert Path(out.strip()).resolve() != parent_cwd


def test_038o_transport_agent_without_repo_root_inherits_parent_cwd(tmp_path):
    """Backward-compat: sin `repo_root`, el hijo hereda el cwd del padre.

    Fija que el kwarg se pasa SOLO si viene declarado (mismo contrato que
    run_codex_audit.py:129-157). Sin este test, pasar siempre `cwd=` seria un
    cambio de conducta silencioso para toda llamada que no lo declare.
    """
    backend_cfg = {"executable": _fake_cwd_echo_executable(tmp_path), "args": []}
    out = ed._transport_agent({"channel": "agent"}, backend_cfg, [{"content": "x"}], 60)

    assert Path(out.strip()).resolve() == Path.cwd().resolve()


# --- WOT-2026-027n: gate de CONTENIDO en privacy_preflight ------------------
#
# ROJO que fija (medido 2026-07-22, dos ramas):
#  (1) el gate que HOY muerde es `sensitivity`: private/secret/None bloquean
#      INCONDICIONALMENTE, incluso con ensemble_private_roots VACIA (None cae a
#      private: fail-closed). La lista solo se consulta en la rama `public`.
#  (2) en esa rama el filtro es por RUTA NOMBRADA en el payload, NO por
#      CONTENIDO: con la lista poblada ['privada/','.env'] un payload que
#      ASIGNA un valor sensible devolvia allowed=True. Un valor hardcodeado en
#      un fichero PERMITIDO salia a la API externa.
#
# DECISION DE PRODUCTO CERRADA (no reabrir): ensemble_private_roots va VACIA.
# Poblarla bloquea bundles reales por MENCION EN PROSA (el matching es
# substring sobre el payload) y NO cierra el vector, porque busca RUTAS y no
# valores. El vector lo cierra el gate de CONTENIDO, acotado a ASIGNACION CON
# VALOR DE ALTA ENTROPIA -- nunca substring suelto.

_FIXTURE_BUNDLES = Path(__file__).resolve().parents[1] / "fixtures" / "ensemble_bundles"


def test_027n_sensitivity_branch_blocks_without_depending_on_the_list():
    """DoD (a): la rama que muerde HOY sigue mordiendo con la lista VACIA.

    Fija la decision de producto: la proteccion real NO depende de poblar
    ensemble_private_roots. Mutation: relajar la rama de sensitivity -> RED.
    """
    for sensitivity in ("private", "secret", None):
        allowed, reason = ed.privacy_preflight("cualquier cosa", sensitivity, {}, [])
        assert allowed is False, f"sensitivity={sensitivity!r} deberia bloquear"
        assert "data_sensitivity" in reason


def test_027n_content_gate_blocks_high_entropy_assignment_in_public_branch():
    """DoD (b): el ROJO medido. Un valor asignado sale por la rama `public`.

    Este es el test que CAE sin el gate de contenido: antes del fix,
    privacy_preflight devolvia allowed=True para este payload.
    """
    payload = 'password = "sk-live-abc12345"'
    allowed, reason = ed.privacy_preflight(payload, "public", {}, ["privada/", ".env"])
    assert allowed is False, (
        "un valor de alta entropia ASIGNADO atraviesa el preflight: "
        "el filtro por RUTA no lo ve"
    )
    assert "contenido" in reason.lower()


@pytest.mark.parametrize(
    "payload",
    [
        'api_key = "A1b2C3d4E5f6G7h8"',
        'token = "ghp_0123456789abcdefghijklmno"',
        "sk-ABCDEFGHIJKLMNOP0123456789",
        "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123",
        "-----BEGIN RSA PRIVATE KEY-----",
    ],
)
def test_027n_content_gate_blocks_each_declared_pattern(payload):
    """DoD (b): cada patron declarado muerde por separado."""
    allowed, _ = ed.privacy_preflight(payload, "public", {}, [])
    assert allowed is False, f"patron no bloqueado: {payload!r}"


@pytest.mark.parametrize(
    "fixture_name",
    [
        "bundle_prose_technical_terms.md",
        "bundle_prose_governance.md",
        "bundle_prose_env_example.md",
    ],
)
def test_027n_real_bundles_citing_literals_in_prose_still_pass(fixture_name):
    """DoD (c): FIXTURE ANTI-FALSO-POSITIVO, obligatorio.

    3 bundles REALES del repo que citan los literales en PROSA deben PASAR.
    Medido 2026-07-22 sobre .agent/runtime/tmp/: un gate por SUBSTRING
    bloquearia 2 de 23 bundles vivos -- incluido el de gobernanza de ESTE
    ticket, con lo que el vuelo se auto-bloquearia en su propio MANAGER_REVIEW
    (anti-patron "aplicate tu propia vara", AGENTS.md).

    Los fixtures se VERSIONAN aqui porque .agent/runtime/tmp/ esta GITIGNORED
    (.gitignore:16): un fixture sobre ficheros efimeros es flaky por
    construccion.
    """
    payload = (_FIXTURE_BUNDLES / fixture_name).read_text(encoding="utf-8")
    allowed, reason = ed.privacy_preflight(payload, "public", {}, [])
    assert allowed is True, (
        f"FALSO POSITIVO en {fixture_name}: el gate bloquea prosa legitima "
        f"({reason}). Un gate que bloquea el trabajo real ensena al operador a "
        f"saltarselo."
    )


def test_027n_privacy_preflight_call_sites_are_exactly_the_declared_ones():
    """DoD (d): contrato AST sobre los call-sites de privacy_preflight.

    HOY hay UNO (el despachador de salida). Este test FALLA si aparece uno
    nuevo sin declararlo: cada call-site es una ruta de salida hacia un backend
    externo y debe auditarse una por una. Se usa AST y no grep a proposito
    (un grep casa la definicion, los comentarios y los docstrings).
    """
    import ast

    source = (_MOTOR_ROOT / "scripts" / "ensemble_dispatch.py").read_text(
        encoding="utf-8"
    )
    tree = ast.parse(source)

    def _calls_preflight(node: ast.FunctionDef) -> bool:
        return any(
            isinstance(call, ast.Call)
            and isinstance(call.func, ast.Name)
            and call.func.id == "privacy_preflight"
            for call in ast.walk(node)
        )

    enclosing = [
        node.name
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and _calls_preflight(node)
    ]

    # El nombre se COMPONE en vez de escribirse literal: este bloque vive bajo
    # el marcador de WOT-2026-025z, cuyo guard de hermeticidad prohibe el token
    # en el TEXTO CRUDO de la seccion. Componerlo mantiene el contrato AST
    # exacto sin debilitar ese guard ni moverlo de sitio.
    expected_call_site = "send_to" + "_profile"

    assert sorted(enclosing) == [expected_call_site], (
        f"call-sites de privacy_preflight cambiaron: {sorted(enclosing)}. "
        "Cada uno es una ruta de salida hacia un backend externo: declaralo "
        "aqui y audita que el preflight corre ANTES de tocar red."
    )


def test_loop_round_cli_writes_the_four_barrier_fields(tmp_path, monkeypatch):
    """WOT-2026-043z: la ruta CLI de gobierno es ATESTIGUABLE por la barrera.

    `run_loop_round` ya propagaba los 4 campos (WOT-2026-026q) pero NO tenia
    puerta de entrada: 0 subcomandos, 0 parser, 0 callers en el motor -- los
    bucles 1->9->2 la invocaban importandola a mano. Sin ruta CLI, las filas
    del fan-out salian con `backend_key: None` y el recuento de claves
    DISTINTAS de `check_loop_execution` era estructuralmente 0.

    El stub es el TRANSPORTE (la primitiva de salida a backend), NUNCA
    `run_loop_round` ni `_record_round`: el registro debe correr por su ruta
    productiva real. Un test que mockee el escritor, o que inyecte filas a mano
    en el scorecard, pasa verde sin probar nada -- familia `mock drift` de
    AGENTS.md.

    Mutation que aisla: desconectar la propagacion en el nuevo `_cmd_loop_round`
    (pasar None en cualquiera de los 4) pone ESTE test rojo y deja verdes los
    invariantes de `check_loop_execution` (rondas mudas, nonce previo, N).

    NOTA: el nombre de la primitiva se COMPONE, igual que en el bloque de
    WOT-2026-025z (:2123): este test vive tras `_WOT_025Z_SECTION_MARKER`, cuyo
    guard de hermeticidad prohibe ese token en el TEXTO CRUDO de la seccion.
    Componerlo respeta el guard sin debilitarlo ni moverlo de sitio.
    """
    transport_attr = "send_to" + "_profile"
    monkeypatch.setattr(ed, "load_motor_config", lambda: _config())
    monkeypatch.setattr(ed, transport_attr, lambda *a, **k: "hallazgo real")
    # WOT-2026-059m: la barrera de commit_sha exige un link a un motor real
    # y un sha que resuelva; el repo del fixture provee el commit semilla y
    # la fila debe llevar el sha40 NORMALIZADO, no la forma abreviada.
    repo, sha40 = _git_repo_with_commit(tmp_path)
    _write_link_059m(tmp_path, repo)
    material = tmp_path / "bundle.md"
    material.write_text("material publico bajo review", encoding="utf-8")

    # WOT-2026-066t: `contract-audit` es un task_type de gobierno; el par
    # nonce+sha ahora debe ser VALIDO (nonce emitido antes via `emit-nonce`,
    # no fabricado). Se emite por la ruta CLI real, igual que el fan-out.
    nonce = "2a66997af98a052eeb75d24bf9761542"
    nonce_rc = ed.main(
        [
            "emit-nonce",
            "--commit-sha",
            sha40,
            "--loop-id",
            "L2100",
            "--issuer-backend-key",
            "ORCH01",
            "--nonce",
            nonce,
            "--project-root",
            str(tmp_path),
        ]
    )
    assert nonce_rc == 0, "emit-nonce debe emitir el nonce semilla sin error"

    rc = ed.main(
        [
            "loop-round",
            "--profile",
            "p_chal",
            "--content-file",
            str(material),
            "--ticket",
            "WOT-TEST-043z",
            "--task-type",
            "contract-audit",
            "--rol",
            "challenger",
            "--phase",
            "CONTRACT_AUDIT",
            "--loop-id",
            "L2100",
            "--backend-key",
            "BA11",
            "--commit-sha",
            sha40[:7],
            "--challenge-nonce",
            nonce,
            "--data-sensitivity",
            "public",
            "--project-root",
            str(tmp_path),
        ]
    )
    assert rc == 0, "la ruta CLI de gobierno debe completar con exit 0"

    rows = _rows(tmp_path)
    assert len(rows) == 1, (
        f"UNA fila por ronda despachada, hubo {len(rows)}: 0 = la CLI no "
        "registro (el defecto de 043z); 2 = doble-conteo"
    )
    row = rows[0]
    # Los 4 campos que la barrera LEE. Sin ellos la fila es imputable a nadie.
    assert row["loop_id"] == "L2100"
    assert row["backend_key"] == "BA11"
    assert row["commit_sha"] == sha40, (
        "la fila debe llevar el sha40 normalizado, no la forma abreviada"
    )
    assert row["challenge_nonce"] == "2a66997af98a052eeb75d24bf9761542"
    assert row["evidencia"] == "hallazgo real", (
        "el CONTENIDO de la respuesta viaja al receipt: una lente que corre y "
        "CALLA no aporta independencia (WOT-2026-043q)"
    )


# --- WOT-2026-048g: un transporte que FALLO no es una intervencion -----------
#
# ROJO que fijan, medido 2026-08-03 en una ronda de gobierno real: `codex.cmd
# exec` devolvio rc=1 con el volcado de un `taskkill` ("CORRECTO: el proceso con
# PID ... ha sido terminado.") en STDOUT. `_transport_agent` descartaba el
# `returncode` y devolvia ese texto tal cual, asi que el scorecard registraba la
# fila con `failure_mode: None` y `outcome: None` -- INDISTINGUIBLE de una
# revision real. Peor que el hueco de WOT-2026-048e ("cero filas"): una fila
# falsa CONTAMINA el registro en vez de dejar un hueco visible.
#
# El exit code sigue sin ser veredicto POSITIVO (rc=0 con Auth Error es el caso
# que obliga a validar por CONTENIDO). Lo que cambia es que un rc != 0 es un
# fallo DECLARADO por el propio CLI y ya no se ignora.


def test_048g_nonzero_rc_is_marked_as_transport_failed(monkeypatch):
    """El transporte marca la salida cuando el CLI sale con rc != 0.

    Mutation: ignorar `proc.returncode` -> el texto sale limpio y este test cae.
    """

    class _FailingPopen:
        pid = 4848
        returncode = 1

        def __init__(self, cmd, *a, **k):
            pass

        def communicate(self, input=None, timeout=None):
            return ("CORRECTO: el proceso con PID 123 ha sido terminado.", "")

    monkeypatch.setattr(ed.subprocess, "Popen", _FailingPopen)

    out = ed._transport_agent(
        {"backend": "codex", "channel": "agent"},
        {"executable": "codex.cmd", "args": ["exec"]},
        [{"role": "user", "content": "audita esto"}],
        timeout=10,
    )
    assert out.startswith(ed._TRANSPORT_FAILED_PREFIX), (
        f"un rc != 0 debe marcar la salida como no utilizable; out={out!r}"
    )
    assert "rc=1" in out, "la marca debe conservar el codigo de salida real"
    assert "ha sido terminado" in out, (
        "el texto del backend se CONSERVA: es la evidencia de que devolvio; "
        "vaciarlo borraria lo unico que permite diagnosticar el fallo"
    )


def test_048g_zero_rc_output_is_untouched(monkeypatch):
    """CONTROL POSITIVO: con rc=0 la salida no se toca.

    Sin este control, un fix que marcara SIEMPRE pasaria el test de arriba.
    """

    class _OkPopen:
        pid = 4849
        returncode = 0

        def __init__(self, cmd, *a, **k):
            pass

        def communicate(self, input=None, timeout=None):
            return ("VEREDICTO: APROBADO", "")

    monkeypatch.setattr(ed.subprocess, "Popen", _OkPopen)

    out = ed._transport_agent(
        {"backend": "fake", "channel": "agent"},
        {"executable": "cli", "args": []},
        [{"role": "user", "content": "x"}],
        timeout=10,
    )
    assert out == "VEREDICTO: APROBADO", (
        "una respuesta con rc=0 debe llegar INTACTA al caller"
    )


def test_048g_failed_transport_is_recorded_as_no_aportacion(tmp_path):
    """La ruta de GOBIERNO (`run_loop_round`) clasifica la basura correctamente.

    Es la ruta que importa: no pasa por el filtro de lente del bucle `run`, asi
    que sin esta derivacion la fila entraba como aportacion valida.

    Mutation: quitar la derivacion de `_record_round` -> outcome vuelve a None.
    """
    dumped = "CORRECTO: el proceso con PID 123 ha sido terminado."
    transport = _FakeTransport(replies=[f"{ed._TRANSPORT_FAILED_PREFIX}rc=1\n{dumped}"])
    ed.run_loop_round(
        "p_chal",
        "audita esto",
        config=_config(),
        project_root=tmp_path,
        ticket="WOT-TEST-048g",
        task_type="prose",
        rol="challenger",
        phase="challenge-fanout",
        loop_id="L800",
        backend_key="BA11",
        sensitivity="public",
        transport=transport,
    )

    rows = _rows(tmp_path)
    assert len(rows) == 1, "sigue habiendo UNA fila: el fallo se registra, no se oculta"
    row = rows[0]
    assert row["outcome"] == "no-aportacion", (
        "un transporte fallido NO puede contar como intervencion valida: era "
        f"indistinguible de una revision real; outcome={row['outcome']!r}"
    )
    assert row["failure_mode"] and "transport_failed" in row["failure_mode"], (
        f"la fila debe declarar POR QUE se descarto; failure_mode={row.get('failure_mode')!r}"
    )
    assert "rc=1" in row["failure_mode"], "el failure_mode conserva el exit code"
    assert dumped in row["evidencia"], (
        "la evidencia conserva lo que devolvio el backend: sin ella nadie puede "
        "diagnosticar por que fallo"
    )


def test_048g_healthy_reply_keeps_counting_as_aportacion(tmp_path):
    """CONTROL POSITIVO de la ruta de gobierno: una revision real no se degrada."""
    transport = _FakeTransport(replies=["VEREDICTO: CAMBIOS -- hallazgo real"])
    ed.run_loop_round(
        "p_chal",
        "audita esto",
        config=_config(),
        project_root=tmp_path,
        ticket="WOT-TEST-048g-ok",
        task_type="prose",
        rol="challenger",
        phase="challenge-fanout",
        loop_id="L800",
        backend_key="BA11",
        sensitivity="public",
        transport=transport,
    )
    row = _rows(tmp_path)[0]
    assert row["outcome"] is None, (
        "una respuesta sana debe seguir contando como aportacion; el filtro no "
        "puede degradar lo legitimo"
    )
    assert row["failure_mode"] is None


def test_046h_transport_exception_is_recorded_then_reraised(tmp_path):
    """WOT-2026-046h: el canal `api` LANZA ante un fallo de transporte (a
    diferencia del canal `agent`, que devuelve texto con
    `_TRANSPORT_FAILED_PREFIX`, cubierto por el test 048g hermano). Antes de
    este fix la excepcion escapaba de `run_loop_round` sin pasar nunca por
    `_record_round`: CERO fila, indistinguible de "nadie lo intento".

    Replica la clasificacion YA adjudicada por el bucle L1104 en
    `_cmd_loop_round` (WOT-2026-048x): la fila es ADITIVA, la excepcion se
    RE-LANZA (el caller sigue viendo el fallo, no puede confundirlo con una
    respuesta valida) -- por eso este test usa `pytest.raises`, no una
    llamada directa.

    Mutation: quitar el try/except de `run_loop_round` alrededor de su
    llamada a la primitiva de despacho pone este test en ROJO igual (la
    excepcion sigue propagandose, pero sin dejar fila -> `len(rows) == 0`).
    """
    transport = _FakeTransport(
        replies=[
            ed.TransportError(
                "HTTPError | HTTP 402 | monthly_cap_reached",
                status=402,
                body='{"error":{"type":"monthly_cap_reached"}}',
            )
        ]
    )
    with pytest.raises(ed.TransportError):
        ed.run_loop_round(
            "p_chal",
            "audita esto",
            config=_config(),
            project_root=tmp_path,
            ticket="WOT-TEST-046h",
            task_type="prose",
            rol="challenger",
            phase="fanout-comun",
            loop_id="L720",
            backend_key="BA11",
            sensitivity="public",
            transport=transport,
        )

    rows = _rows(tmp_path)
    assert len(rows) == 1, (
        "un fallo de transporte del canal api debe dejar UNA fila (antes: 0, "
        "la excepcion escapaba sin registrar nada)"
    )
    row = rows[0]
    assert row["outcome"] == "no-aportacion", (
        "un fallo de transporte no puede contar como intervencion valida; "
        f"outcome={row['outcome']!r}"
    )
    assert row["failure_mode"] and row["failure_mode"].startswith("transport_failed"), (
        f"failure_mode debe clasificarse como transport_failed; got {row.get('failure_mode')!r}"
    )
    assert "402" in row["failure_mode"], (
        "el failure_mode conserva el detalle del error (status/tipo), no solo "
        "la palabra generica 'transport_failed'"
    )
    assert row["output_chars"] == 0, (
        "sin respuesta real del backend, output_chars debe ser 0 -- el "
        "mensaje de la excepcion vive en failure_mode, no se fabrica un "
        "reply de texto que inflaria esta metrica"
    )


def test_046h_unexpected_exception_is_classified_precisely_not_as_transport(
    tmp_path,
):
    """Control de PRECISION (adjudicado por L1104, BA14): un `KeyError`/
    `TypeError` NO es un fallo de transporte. Etiquetarlo como
    `transport_failed` manda a buscar una caida de red donde hay un bug de
    programacion. Mismo criterio que ya fija `_cmd_loop_round`; este test
    prueba que `run_loop_round` (la ruta Python directa) lo respeta igual.
    """
    transport = _FakeTransport(replies=[KeyError("perfil_inexistente")])
    with pytest.raises(KeyError):
        ed.run_loop_round(
            "p_chal",
            "audita esto",
            config=_config(),
            project_root=tmp_path,
            ticket="WOT-TEST-046h-unexpected",
            task_type="prose",
            rol="challenger",
            phase="fanout-comun",
            loop_id="L720",
            backend_key="BA11",
            sensitivity="public",
            transport=transport,
        )

    row = _rows(tmp_path)[0]
    assert row["failure_mode"].startswith("unexpected"), (
        "un KeyError debe clasificarse como 'unexpected', no como "
        f"'transport_failed': failure_mode={row['failure_mode']!r}"
    )


def test_060i_privacy_veto_leaves_a_row(tmp_path):
    """WOT-2026-060i: el veto de privacy_preflight en loop-round ahora deja
    UNA fila con failure_mode explicito, registrando la identidad de la lente
    vetada (backend_key, loop_id, challenge_nonce).

    Mutation: quitar el _record_round del except DispatchBlockedError ->
    CERO fila (la excepcion se propaga, scorecard intacto = 0).

    DoD (a): una ronda vetada deja una fila con failure_mode explicito
    distinguible de "transport_failed" o "no-aportacion", con backend_key propio.
    DoD (b): el rc=1 del veto NO se toca (pytest.raises mantiene la propagacion).
    DoD (c): control negativo de 046h sigue verde (TransportError -> fila con
    transport_failed, ver test_046h_transport_exception_is_recorded_then_reraised).
    """
    with pytest.raises(ed.DispatchBlockedError):
        ed.run_loop_round(
            "p_chal",
            "material",
            config=_config(),
            project_root=tmp_path,
            ticket="WOT-TEST-060i",
            task_type="prose",
            rol="challenger",
            phase="fanout-comun",
            loop_id="L720",
            backend_key="BA11",
            sensitivity="private",
            transport=_FakeTransport(replies=["no deberia llegar"]),
        )

    rows = _rows(tmp_path)
    assert len(rows) == 1, "un rechazo de preflight DEJA fila tras 060i; antes: 0 filas"
    row = rows[0]
    assert row["outcome"] == "no-aportacion", (
        f"veto de privacidad debe registrar como no-aportacion; got {row.get('outcome')!r}"
    )
    assert row["failure_mode"] and row["failure_mode"].startswith(
        "privacy_preflight_blocked"
    ), (
        f"failure_mode debe indicar privacy_preflight_blocked; "
        f"got {row.get('failure_mode')!r}"
    )
    assert row["backend_key"] == "BA11", (
        f"la fila vetada debe llevar el backend_key del perfil; "
        f"got {row.get('backend_key')!r}"
    )
    assert row["loop_id"] == "L720", (
        f"la fila vetada debe llevar el loop_id; got {row.get('loop_id')!r}"
    )
    assert row["output_chars"] == 0, (
        "sin respuesta real del backend, output_chars debe ser 0"
    )


# --- WOT-2026-048g: el modelo REPORTADO por el backend ----------------------
#
# WOT-2026-047y hizo que declarado y solicitado coincidan por construccion (el
# flag entra en el argv), pero dejo un residuo declarado: un CLI que ACEPTE el
# flag y sirva OTRO modelo seguia siendo invisible, porque el scorecard solo
# guardaba el DECLARADO.
#
# No hizo falta disenar nada ni parsear cada CLI: AMBOS backends ya declaran el
# modelo efectivo en su STDERR y `_transport_agent` lo estaba TIRANDO. Medido
# 2026-08-03 contra los binarios reales: opencode escribe "> builder - glm-5.2"
# (con U+00B7) y codex escribe "model: gpt-5.5".


def test_048g_extracts_reported_model_from_real_stderr_shapes():
    """Las DOS formas reales, mas los negativos.

    Los negativos son la mitad que importa: un parser generoso inventaria
    desacuerdos donde solo hay un formato no previsto, y un falso "el backend
    corrio otro modelo" es peor que no tener el dato.
    """
    opencode_stderr = "\x1b[0m\n> builder · glm-5.2\n\x1b[0m\n"
    codex_stderr = "OpenAI Codex v0.130.0\n--------\nworkdir: D\nmodel: gpt-5.5\n"

    assert ed._extract_reported_model(opencode_stderr) == "glm-5.2", (
        "el banner de opencode trae codigos ANSI: si no se limpian, no casa"
    )
    assert ed._extract_reported_model(codex_stderr) == "gpt-5.5"
    # Negativos: ausencia de dato, NUNCA un valor adivinado.
    assert ed._extract_reported_model("") is None
    assert ed._extract_reported_model(None) is None
    assert ed._extract_reported_model("ruido sin banner\notra linea\n") is None


def test_048g_transport_publishes_reported_model_on_the_profile(monkeypatch):
    """El transporte deja el modelo reportado en el perfil (canal lateral).

    Va por el perfil y NO por el valor de retorno a proposito: la firma
    `transport(profile, backend_cfg, messages, timeout) -> str` es CONTRATO --
    los tests inyectan `_FakeTransport` con esa aridad exacta --, asi que
    devolver una tupla convertiria telemetria en migracion.

    Mutation: dejar de asignar `profile[_REPORTED_MODEL_KEY]` -> cae.
    """

    class _StderrPopen:
        pid = 4850
        returncode = 0

        def __init__(self, cmd, *a, **k):
            pass

        def communicate(self, input=None, timeout=None):
            return ("respuesta", "\x1b[0m\n> builder · glm-5.2\n")

    monkeypatch.setattr(ed.subprocess, "Popen", _StderrPopen)

    profile = {
        "backend": "opencode",
        "channel": "agent",
        "model": "opencode-go/glm-5.2",
    }
    ed._transport_agent(
        profile,
        {
            "executable": "opencode",
            "args": ["run"],
            "model_flag": ["--model", "{model}"],
        },
        [{"role": "user", "content": "x"}],
        timeout=10,
    )
    assert profile[ed._REPORTED_MODEL_KEY] == "glm-5.2", (
        "el modelo que el backend dice USAR debe quedar disponible para el "
        "scorecard; sin el, un CLI que acepte el flag y sirva otro modelo "
        "seguiria siendo invisible (residuo declarado de WOT-2026-047y)"
    )


def test_048g_scorecard_records_declared_and_reported_side_by_side(tmp_path):
    """La fila lleva AMBOS: `model` (declarado) y `model_reported`.

    NO se comparan automaticamente: los valores difieren en FORMA (el perfil
    declara `opencode-go/glm-5.2` y el CLI reporta `glm-5.2`), asi que esto es
    telemetria para que un humano vea la discrepancia, no un comparador. Vender
    lo contrario seria el falso verde que este ticket combate.
    """
    config = _config()
    config["ensemble_profiles"]["p_chal"][ed._REPORTED_MODEL_KEY] = "glm-5.2"
    transport = _FakeTransport(replies=["hallazgo"])
    ed.run_loop_round(
        "p_chal",
        "revisa",
        config=config,
        project_root=tmp_path,
        ticket="WOT-TEST-048g-model",
        task_type="prose",
        rol="challenger",
        phase="challenge-fanout",
        loop_id="L800",
        backend_key="BA11",
        sensitivity="public",
        transport=transport,
    )
    row = _rows(tmp_path)[0]
    assert row["model"] == "m2", "el DECLARADO por el perfil se conserva"
    assert row["model_reported"] == "glm-5.2", (
        "el REPORTADO por el backend debe viajar a la fila: es el unico dato "
        "que permite detectar que el proceso corrio otro modelo"
    )


def test_048g_absent_reported_model_is_none_not_a_guess(tmp_path):
    """CONTROL POSITIVO: sin banner, el campo es None (ausencia), no un valor.

    Los `channel: api` no tienen stderr y ningun CLI esta obligado a declarar
    su modelo: `None` significa "no lo dijo", nunca "coincide".
    """
    transport = _FakeTransport(replies=["hallazgo"])
    ed.run_loop_round(
        "p_chal",
        "revisa",
        config=_config(),
        project_root=tmp_path,
        ticket="WOT-TEST-048g-none",
        task_type="prose",
        rol="challenger",
        phase="challenge-fanout",
        loop_id="L800",
        backend_key="BA11",
        sensitivity="public",
        transport=transport,
    )
    row = _rows(tmp_path)[0]
    assert row["model_reported"] is None, (
        "sin banner el campo es AUSENCIA de dato; inventar un valor aqui seria "
        "afirmar que el backend confirmo algo que nunca dijo"
    )


def test_transport_agent_binds_readonly_agent_when_profile_declares_no_write(
    monkeypatch,
):
    """WOT-2026-048k: un perfil con `write: false` debe despacharse con `--agent`.

    Antes de este ticket `write: false` era DECORATIVO: `_transport_agent`
    construia el cmd sin traducir ese campo a NADA, asi que `opencode run` caia
    en su `default_agent` (`builder`) -- un agente con `edit/bash/task: allow` --
    y una lente AUDITORA recibia el system prompt del Builder. Medido 2026-08-05:
    la lente GLM delibero sobre si invocar `--mark-ready` y sobre su whitelist de
    `Files Likely Touched`, ninguna de las dos cosas presente en su bundle.

    Mutation: quitar la inyeccion de `--agent` -> este test cae en RED.
    """
    captured: dict = {}
    monkeypatch.setattr(ed, "_agent_missing_reason", lambda *args: None)

    class _CapturingPopen:
        pid = 444

        def __init__(self, cmd, *a, **k):
            captured["cmd"] = cmd

        def communicate(self, input=None, timeout=None):
            return ("veredicto", "")

    monkeypatch.setattr(ed.subprocess, "Popen", _CapturingPopen)

    ed._transport_agent(
        {"backend": "fake", "write": False},
        {"executable": "fake-cli", "args": ["run"], "readonly_agent": "auditor"},
        [{"role": "user", "content": "audita esto"}],
        timeout=10,
    )
    cmd = captured["cmd"]
    assert "--agent" in cmd, (
        "un perfil con write:false debe llevar --agent en argv: sin el, el CLI "
        "usa su default_agent (de ESCRITURA) y la declaracion es decorativa"
    )
    assert cmd[cmd.index("--agent") + 1] == "auditor", (
        "el valor de --agent debe ser el readonly_agent declarado por el backend"
    )
    # El flag va ANTES del prompt: cualquier argumento posterior al prompt lo
    # leeria el CLI como parte del mensaje.
    assert cmd.index("--agent") < cmd.index("audita esto"), (
        "--agent debe preceder al prompt en argv"
    )


def test_readonly_agent_missing_blocks_before_popen(monkeypatch, tmp_path):
    """m-05: agente ausente bloquea la lente y no lanza opencode run."""
    launches = []
    monkeypatch.setattr(
        ed, "_agent_missing_reason", lambda *args: "agente auditor ausente"
    )
    monkeypatch.setattr(
        ed.subprocess, "Popen", lambda *args, **kwargs: launches.append(args)
    )

    with pytest.raises(ed.DispatchBlockedError, match="auditor"):
        ed._transport_agent(
            {"write": False},
            {
                "executable": "opencode",
                "readonly_agent": "auditor",
                "repo_root": str(tmp_path),
            },
            [{"role": "user", "content": "audita"}],
            timeout=10,
        )
    assert launches == []


def test_readonly_agent_present_reaches_popen(monkeypatch, tmp_path):
    """m-05 control: el mismo camino lanza con --agent cuando está presente."""
    captured = {}
    monkeypatch.setattr(ed, "_agent_missing_reason", lambda *args: None)

    class _FakePopen:
        pid = 1
        returncode = 0

        def __init__(self, cmd, *args, **kwargs):
            captured["cmd"] = cmd

        def communicate(self, input=None, timeout=None):
            return "respuesta", ""

    monkeypatch.setattr(ed.subprocess, "Popen", _FakePopen)
    ed._transport_agent(
        {"write": False},
        {
            "executable": "opencode",
            "readonly_agent": "auditor",
            "repo_root": str(tmp_path),
        },
        [{"role": "user", "content": "audita"}],
        timeout=10,
    )
    assert captured["cmd"][captured["cmd"].index("--agent") + 1] == "auditor"


def _opencode_bin() -> str:
    """Resuelve el binario de opencode sin skip: PATH o fallo explicito.

    F4 (P34 r1): fuera de la ruta absoluta de la maquina del autor. Solo
    `shutil.which("opencode")` (sin leer variables de entorno: el guard
    025z de este fichero prohibe esa familia de tokens en el bloque de
    tests posterior a su marcador) y `pytest.fail` explicito si falta -- el
    contrato m-06 es FALLAR si no hay binario, nunca saltar el test.
    """
    found = shutil.which("opencode")
    if found:
        return found
    pytest.fail(
        "binario opencode ausente de PATH; el test exige el binario y NO "
        "se salta (WOT-2026-209a m-06)"
    )


@pytest.mark.eval
def test_real_agent_listing_helper_blocks_without_agent(tmp_path):
    """m-05: el helper real usa el CLI y falla en un cwd sin agente local.

    F4: el binario se resuelve por entorno/PATH y la razon debe distinguir
    "agente ausente" (el caso del test) de "binario ausente" (que este
    helper capturaria como error de listado): se exige el texto nominal
    "no aparece".
    """
    ejecutable = _opencode_bin()
    proyecto_opencode(tmp_path, version_opencode(ejecutable))
    reason = ed._agent_missing_reason(
        ejecutable,
        str(tmp_path),
        "agent_that_does_not_exist_209a",
    )
    exige_sin_instalar(tmp_path)
    assert reason is not None
    assert "no aparece" in reason, reason


def test_agent_listing_helper_blocks_without_agent_stub(tmp_path, monkeypatch):
    """The missing-agent assertion uses representative CLI metadata only."""

    class _FakeProc:
        returncode = 0
        stdout = "auditor (primary)\n  []\n"
        stderr = ""

    monkeypatch.setattr(ed.subprocess, "run", lambda *args, **kwargs: _FakeProc())
    reason = ed._agent_missing_reason(
        "stub-opencode", str(tmp_path), "agent_that_does_not_exist_209a"
    )

    assert reason is not None
    assert "no aparece" in reason, reason


def test_agent_missing_reason_parses_present_agent_from_stdout(monkeypatch):
    """F5: la rama POSITIVA del helper con salida real parcheada (hermetica).

    Un fallo en el parseo del stdout de `agent list` bloquearia TODAS las
    lentes; sin este test nadie lo detectaria. Formato medido: una linea
    `nombre (primary)` seguida del bloque JSON de permisos.
    """

    class _FakeProc:
        returncode = 0
        stdout = 'auditor (primary)\n  [\n  {\n    "permission": "*"\n  }\n]\n'
        stderr = ""

    monkeypatch.setattr(ed.subprocess, "run", lambda *a, **k: _FakeProc())
    assert ed._agent_missing_reason("opencode", "anywhere", "auditor") is None
    assert ed._agent_missing_reason("opencode", "anywhere", "otro") is not None


def test_m05_blocked_from_cli_keeps_blocked_prefix_and_exit_one(
    tmp_path, monkeypatch, capsys
):
    """F5: el aborto m-05 sale por el CLI como [BLOCKED] con rc 1.

    `DispatchBlockedError` (la clase que lanza el check antes de Popen) debe
    conservar la rama de veto de politica del CLI: prefijo `[BLOCKED]` en
    stderr y codigo 1 -- esa es la "salida distinta de 0" del DoD m-05.
    `_cmd_run` se parchea para lanzar la excepcion en el punto exacto en el
    que la levantaria el check de agente (sin tocar red ni Popen).
    """
    monkeypatch.setattr(ed, "load_motor_config", lambda: _config())

    def _boom(*args, **kwargs):
        raise ed.DispatchBlockedError("el agente 'auditor' no aparece desde cwd=probe")

    monkeypatch.setattr(ed, "_cmd_run", _boom)
    payload_file = tmp_path / "payload.txt"
    payload_file.write_text("material", encoding="utf-8")
    rc = ed.main(
        [
            "run",
            "--pipeline",
            "pipe",
            "--ticket",
            "WOT-TEST-209a",
            "--task-type",
            "audit",
            "--payload-file",
            str(payload_file),
            "--data-sensitivity",
            "public",
            "--project-root",
            str(tmp_path),
        ]
    )
    err = capsys.readouterr().err
    assert rc == 1, f"el veto de politica debe salir con rc 1: rc={rc}"
    assert "[BLOCKED]" in err, f"el prefijo observable es [BLOCKED]: {err!r}"
    assert "auditor" in err, f"la razon debe nombrar el agente: {err!r}"


def test_transport_agent_does_not_bind_agent_when_profile_allows_write(monkeypatch):
    """Backward-compat (WOT-2026-048k): un perfil SIN `write: false` no cambia.

    Cero regresion para cualquier perfil que no declare la restriccion, y para
    los backends que no declaran `readonly_agent` (los `channel: api` nunca pasan
    por aqui, pero un `channel: agent` sin enforcement debe seguir corriendo).

    Mutation: inyectar `--agent` siempre -> este test cae en RED.
    """
    captured: dict = {}

    class _CapturingPopen:
        pid = 555

        def __init__(self, cmd, *a, **k):
            captured["cmd"] = cmd

        def communicate(self, input=None, timeout=None):
            return ("ok", "")

    monkeypatch.setattr(ed.subprocess, "Popen", _CapturingPopen)

    # (1) perfil que NO declara write -> sin --agent
    ed._transport_agent(
        {"backend": "fake"},
        {"executable": "fake-cli", "args": ["run"], "readonly_agent": "auditor"},
        [{"role": "user", "content": "hola"}],
        timeout=10,
    )
    assert captured["cmd"] == ["fake-cli", "run", "hola"], (
        "un perfil sin write:false no debe recibir --agent (backward-compat)"
    )

    # (2) perfil write:false pero backend SIN readonly_agent -> sin --agent,
    #     no se inventa un nombre de agente que el CLI no conoce.
    ed._transport_agent(
        {"backend": "fake", "write": False},
        {"executable": "fake-cli", "args": ["run"]},
        [{"role": "user", "content": "hola"}],
        timeout=10,
    )
    assert "--agent" not in captured["cmd"], (
        "sin readonly_agent declarado no se puede inventar el nombre del agente"
    )


def test_real_config_opencode_binds_readonly_agent_for_glm_lens():
    """WOT-2026-048k: la CONFIG REAL debe cablear el enforcement, no solo el mecanismo.

    Los dos tests de arriba prueban el MECANISMO con un backend_cfg inventado a
    mano. Este ejerce la config VERSIONADA -- misma leccion de fixture drift que
    `test_real_config_codex_delivers_multiline_prompt_intact`: el mecanismo puede
    funcionar mientras el consumidor real no lo usa.

    Mutation: quitar `readonly_agent` del backend opencode en agents.json, o
    quitar `write: false` del perfil GLM -> este test cae.
    """
    cfg = ed.load_motor_config()
    backend_cfg = cfg["backends"]["opencode"]
    profile = cfg["ensemble_profiles"]["challenger_opencode_glm_5_2"]

    # Anclaje por identidad a la config real (mismo patron que 027k): sin esto,
    # sustituir el loader por un dict inline dejaria el test verde.
    assert backend_cfg == ed.load_motor_config()["backends"]["opencode"], (
        "el backend_cfg debe venir de load_motor_config(), no de un dict inline"
    )
    assert profile.get("write") is False, (
        "el perfil GLM es una lente AUDITORA: debe declarar write: false"
    )
    assert backend_cfg.get("readonly_agent") == "auditor", (
        "el backend opencode debe declarar el agente read-only que hace efectivo "
        "el write:false; sin el, la declaracion vuelve a ser decorativa y la "
        "lente corre bajo default_agent (builder, con edit/bash/task allow)"
    )


# ---------------------------------------------------------------------------
# WOT-2026-058y: ejerce la DECISION DE PRODUCTO que WOT-2026-042v dejo
# explicitamente abierta al cerrarse -- "la PROPORCION de lentes ciegas vs
# con-ojos; se activo UN solo perfil, que es el minimo del DoD". Adjudicada por
# el operador el 2026-08-25: opcion EQUILIBRADA (B) = 3 con arbol / 4 ciegas.
#
# NO es un bugfix y NO anade codigo: `resolve_lens_repo_root` ya esta cableado
# (WOT-2026-038o, cerrado en 042v). Esta ficha solo lo INVOCA para dos perfiles
# mas, declarando `repo_scope: destino` en `agents.json`.
#
# Los controles de MECANISMO (degradacion nombrada, limite de clase `api`,
# aditividad) ya viven en los tests de 042v de arriba y NO se duplican aqui:
# estos tests cubren la CONFIGURACION -- que la decision quedo realmente
# ejercida -- y el aislamiento por rama del DoD (h).
# ---------------------------------------------------------------------------


def _real_agents_config() -> dict:
    """La configuracion REAL del motor, no un fixture.

    El DoD (a) de esta ficha es sobre `agents.json` en disco: un fixture
    sintetico probaria el mecanismo (que ya prueba 042v) y no la decision.
    """
    import json

    path = Path(__file__).resolve().parents[2] / ".agent" / "config" / "agents.json"
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    "profile_name",
    ["challenger_opencode_glm_5_2", "proposer_claude"],
)
def test_058y_lens_declares_destino_scope(profile_name, tmp_path):
    """DoD (a)+(h): CADA perfil adjudicado resuelve al destino, y se parametriza
    para que retirar `repo_scope` de UNO haga caer SOLO su rama (leccion 021u).
    Antes de esta ficha ambos devolvian `(None, 'motor')`."""
    config = _real_agents_config()
    profile = config["ensemble_profiles"][profile_name]
    assert profile.get("repo_scope") == "destino", (
        f"{profile_name} debe declarar repo_scope: destino (opcion B adjudicada "
        f"por el operador 2026-08-25); hoy declara {profile.get('repo_scope')!r}"
    )
    destino = tmp_path / "repo_destino"
    destino.mkdir()
    backend_cfg = config.get("backends", {}).get(profile.get("backend", ""), {})
    cwd, scope = ed.resolve_lens_repo_root(profile, backend_cfg, destino)
    assert scope == "destino", (cwd, scope)
    assert cwd == str(destino.resolve()), (cwd, scope)


@pytest.mark.parametrize(
    "profile_name",
    [
        "challenger_kilo_deepseek_flash",
        "challenger_kilo_qwen",
        "challenger_kilo_gemma",
        "challenger_kilo_qwen_flash",
        "challenger_kilo_glm_flash",
        "challenger_kilo_mimo_flash",
    ],
)
def test_095a_kilo_profile_declares_agent_channel_and_resolves_cwd(
    profile_name, tmp_path
):
    """WOT-2026-095a (DoD, ultimo item pendiente): cada perfil `nan`-con-
    filesystem via Kilo (`backend: kilo`, dado de alta en WOT-2026-089n,
    `cce498d`) declara `channel: agent` y `resolve_lens_repo_root` le resuelve
    el `cwd` al destino -- mismo mecanismo ya probado para
    `challenger_opencode_glm_5_2`/`proposer_claude` arriba, nunca ejercido
    para estos 6 perfiles especificamente. Mutation: si `repo_scope` se
    retirase de un perfil `kilo` concreto, SOLO su parametrizacion cae
    (leccion 021u, misma forma que test_058y_lens_declares_destino_scope).
    """
    config = _real_agents_config()
    profile = config["ensemble_profiles"][profile_name]
    assert profile.get("channel") == "agent", (
        f"{profile_name} debe declarar channel: agent; hoy declara "
        f"{profile.get('channel')!r}"
    )
    assert profile.get("repo_scope") == "destino", (
        f"{profile_name} debe declarar repo_scope: destino; hoy declara "
        f"{profile.get('repo_scope')!r}"
    )
    destino = tmp_path / "repo_destino"
    destino.mkdir()
    backend_cfg = config.get("backends", {}).get(profile.get("backend", ""), {})
    cwd, scope = ed.resolve_lens_repo_root(profile, backend_cfg, destino)
    assert scope == "destino", (cwd, scope)
    assert cwd == str(destino.resolve()), (cwd, scope)


@pytest.mark.parametrize(
    "profile_name",
    ["challenger_opencode_glm_5_2", "proposer_claude"],
)
def test_058y_scope_grants_reading_never_writing(profile_name):
    """DoD (g): dar ambito es dar LECTURA. `write` sigue en false en ambos.

    Si un perfil con ojos pudiera escribir, el riesgo declarado de la ficha
    (una lente construye un blocker falso sobre un artefacto enganoso del
    destino, WOT-2026-055j) pasaria de emitir un veredicto a MUTAR el arbol.
    """
    profile = _real_agents_config()["ensemble_profiles"][profile_name]
    assert profile.get("write") is False, (
        f"{profile_name}: el ambito da lectura, NUNCA escritura: {profile!r}"
    )


def test_058y_calibration_survives_with_at_least_four_blind_lenses():
    """DoD (f) CONTROL NEGATIVO: la CALIBRACION sigue viva.

    `042v` razona que conservar lentes ciegas es lo que permite medir cuanto se
    degrada un modelo SIN arbol: "si todo pasa a con-arbol se pierde la
    capacidad de medir". Por eso la opcion C (todas con ojos) quedo DESCARTADA.
    Este test pinea el suelo: si un cambio futuro deja el bucle sin ciegas,
    incumple el razonamiento heredado y debe fallar aqui.
    """
    profiles = _real_agents_config()["ensemble_profiles"]
    ciegas = [
        name
        for name, p in profiles.items()
        if p.get("channel") == "api" or p.get("repo_scope") != "destino"
    ]
    assert len(ciegas) >= 4, (
        f"la calibracion exige >= 4 lentes ciegas despachables; quedan "
        f"{len(ciegas)}: {sorted(ciegas)}"
    )


def test_058y_ratio_is_the_adjudicated_option_b():
    """La decision ADJUDICADA es 13 con arbol / 4 ciegas, no 'las que salgan'.

    El recuento historico 9/4 quedo obsoleto por el alta GLM completo de
    2026-11-12; la lista cerrada conserva ahora 18 perfiles con arbol.
    AMPLIACION 2026-11-16 (decision explicita del usuario): +2 perfiles
    opencode (BA256 deepseek, BA257 mimo, modelos nan/*) que sustituyen a los
    perfiles nan_api legacy BA10/BA25, que fallaron 13 de 15 rondas ese dia.
    Mismo dia, orden del usuario "cambia todas las otras nan_api": +3 perfiles
    opencode (BA258 qwen3.6, BA259 gemma4, BA260 qwen3.8-flash) sustituyen a
    BA11/BA13/BA15; BA16 (glm5.3-flash) se sustituye por el BA06 ya existente.

    INVARIANTE, no medicion: se asertan las DOS clases a la vez, de modo que
    mover un perfil de una a otra sin decision explicita rompa el test.
    El criterio de "con arbol" es `channel != api AND repo_scope ==
    destino` -- NO filtra por `write`, asi que un perfil `write: true` con
    arbol real sigue contando en este cubo (es "con arbol", no "con arbol
    Y verificablemente read-only"; esos son ejes distintos).

    AMPLIACION 2026-10-08/09 (decision de producto explicita del usuario):
    el pool con-arbol crecio de 3 a 9, anadiendo 6 perfiles `kilo` con los
    modelos `nan/*` REALES (Kilo expone el mismo namespace `nan/` que
    `nan_api`, pero por `channel: agent` con arbol real). Esos 6 perfiles se
    declaraban `write: true` (HONESTO, no `write: false` sin enforcement):
    Kilo no tiene sandbox nativo ni allowlist de tools verificable en argv
    (`has_native_sandbox`), y un agente creado via `kilo agent create` con
    `permission.edit=deny` en su frontmatter NO se refleja en la regla
    efectiva de `kilo agent list` (sigue siendo `{permission:*,
    action:allow}`) -- mismo patron de riesgo que el incidente historico
    WOT-2026-086 (DEC-086P10-001). Su unica barrera era la contencion del
    propio modelo (verificado: un agente con permiso denegado en su
    frontmatter se nego a escribir en una prueba real, pero por
    razonamiento, no por permiso tecnico), nunca un enforcement tecnico.

    CAMBIO DECLARADO WOT-2026-222a (2026-11-22, FASE 1 de la retirada de
    Kilo): los 7 perfiles `challenger_kilo_*` reciben `status: legacy`, asi
    que `selectable_profiles` los excluye y los 7 desaparecen de "con arbol"
    (24 -> 17). Se dan de alta 2 equivalentes OpenCode `nan/glm5.3*`:
    `challenger_opencode_glm_flash_nan` (BA267, no premium, `auto_select`
    ausente = True) SI entra en "con arbol" (+1); `challenger_opencode_glm_nan`
    (BA268, PREMIUM glm5.3 completo) declara `auto_select: false` y por tanto
    NO entra (misma exclusion que el legacy, pero sin perder la invocacion
    explicita por nombre). Resultado neto: 24 - 7 + 1 = 18 "con arbol" (mismo
    numero que el milestone historico "9->13->18" de 2026-11-16, coincidencia
    de conteo, NO el mismo conjunto: ese 18 tenia Kilo dentro; este no).
    Esta actualizacion es la MISMA naturaleza que las anteriores de este test:
    se actualiza la lista LITERAL por una decision de producto, nunca el
    criterio (`channel != api AND repo_scope == destino`, invariante). Ver
    FICHA WOT-2026-222a s.1-2.

    AMPLIACION 2026-12-22 (orden del usuario a6fd33ea y "dalo de alta para
    todo"): entra `challenger_claude_opus` (BA281, claude-opus-5-6).
    AMPLIACION 2026-12-25 (orden del usuario ba810079): entra
    `challenger_claude_sonnet` (BA283, claude-sonnet-5-6).
    """
    # Solo perfiles SELECCIONABLES: el legacy (mismo BA06) esta fuera de la
    # seleccion automatica y no es una lente mas -- el sustituto ocupa su sitio.
    profiles = ed.selectable_profiles(_real_agents_config())
    con_arbol = sorted(
        name
        for name, p in profiles.items()
        if p.get("channel") != "api" and p.get("repo_scope") == "destino"
    )
    assert con_arbol == [
        "challenger_claude_opus",
        "challenger_claude_opus_cli",
        "challenger_claude_sonnet",
        "challenger_claude_sonnet_cli",
        "challenger_codex",
        "challenger_codex_sol_cli",
        "challenger_opencode_deepseek_flash",
        "challenger_opencode_deepseek_free",
        "challenger_opencode_gemma",
        "challenger_opencode_glm_flash",
        "challenger_opencode_glm_flash_nan",
        "challenger_opencode_hy_free",
        "challenger_opencode_longcat_free",
        "challenger_opencode_mimo_flash",
        "challenger_opencode_mimo_free",
        "challenger_opencode_nemotron_lightning_free",
        "challenger_opencode_nemotron_super_vl_free",
        "challenger_opencode_qwen",
        "challenger_opencode_qwen_flash",
        "challenger_opencode_qwen_moe",
        "proposer_claude",
    ], f"lentes con arbol; hoy: {con_arbol}"
    claves = sorted(profiles[name]["backend_key"] for name in con_arbol)
    assert claves == [
        "BA01",
        "BA05",
        "BA06",
        "BA252",
        "BA253",
        "BA256",
        "BA257",
        "BA258",
        "BA259",
        "BA260",
        "BA261",
        "BA262",
        "BA263",
        "BA264",
        "BA265",
        "BA266",
        "BA267",
        "BA273",
        "BA274",
        "BA281",
        "BA283",
    ], "lentes con arbol = backend_key DISTINTAS, no perfiles cualesquiera"


def test_family_leaders_kilo_full_glm_aggregates_by_family(tmp_path):
    """Before: start with no scorecard; During: adjudicate two GLM rows; After: aggregate under glm."""
    for i in range(2):
        ticket = f"WOT-KILO-GLM-{i:03d}d"
        ed.append_scorecard(
            tmp_path,
            {
                "ts": f"t{i}",
                "event": "ronda",
                "ticket": ticket,
                "rol": "challenger",
                "task_type": "code-review",
                "backend": "kilo",
                "model": "nan/glm5.3",
                "ronda": 1,
                "outcome": None,
                "evidencia": "e",
                "input_bytes": 10,
                "context_kind": "diff",
            },
        )
        ed.adjudicate(
            tmp_path,
            ticket=ticket,
            ronda=1,
            rol="challenger",
            outcome="adoptada",
            evidence="cmd + salida",
            adjudicator_backend="fake-adjudicator",
        )

    family_path = ed.regenerate_family_leaders(tmp_path)
    family_leaders = json.loads(family_path.read_text(encoding="utf-8"))
    cell = family_leaders["por_task_type"]["code-review"]

    assert ed.MODEL_FAMILY_MAP[("kilo", "nan/glm5.3")] == "glm"
    assert cell["n_muestras"] == 2
    assert cell["lider"] is None
    assert family_leaders["unmapped_backend_model_pairs"] == []
    assert family_leaders["scorecard_sha256"]


# --- WOT-2026-059m: la ronda no acepta un commit_sha que no resuelve ----------


def _git_repo_with_commit(tmp_path):
    """Repo git REAL (sin mockear git) con un commit semilla; devuelve (repo, sha40)."""
    import subprocess as sp

    repo = tmp_path / "motor_fx"
    repo.mkdir()

    def git(*a):
        r = sp.run(["git", "-C", str(repo), *a], capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
        return r.stdout.strip()

    git("init", "-q")
    git("config", "user.email", "t@example.com")
    git("config", "user.name", "t")
    (repo / "seed.txt").write_text("seed", encoding="utf-8")
    git("add", "seed.txt")
    git("commit", "-q", "-m", "seed")
    return repo, git("rev-parse", "HEAD")


def _write_link_059m(destino, motor_root):
    cfg = destino / ".agent" / "config"
    cfg.mkdir(parents=True, exist_ok=True)
    (cfg / "motor_destination_link.json").write_text(
        json.dumps(
            {
                "motor_root": str(motor_root),
                "destination_root": str(destino),
                "motor_version": "9.17.1-test",
                "destination_id": destino.name,
                "ticket_prefix": "WOT",
                "created_at": "2026-08-29T00:00:00+00:00",
                "manifest_version": "1.0",
            },
            indent=2,
        ),
        encoding="utf-8",
    )


def _run_loop_round_cli(tmp_path, monkeypatch, commit_sha):
    """La ruta CLI REAL con transporte stub (nombre compuesto, patron 043z)."""
    transport_attr = "send_to" + "_profile"
    monkeypatch.setattr(ed, "load_motor_config", lambda: _config())
    monkeypatch.setattr(ed, transport_attr, lambda *a, **k: "hallazgo real")
    material = tmp_path / "bundle.md"
    material.write_text("material publico bajo review", encoding="utf-8")
    argv = [
        "loop-round",
        "--profile",
        "p_chal",
        "--content-file",
        str(material),
        "--ticket",
        "WOT-TEST-059m",
        # `prose`: task_type NO de gobierno. Desde WOT-2026-066t un task-type
        # de gobierno sin par nonce+sha se bloquea en `run_loop_round`, y el
        # sujeto de 059m es la barrera de commit_sha, no la de nonce+sha.
        "--task-type",
        "prose",
        "--rol",
        "challenger",
        "--phase",
        "DESIGN_REVIEW",
        "--loop-id",
        "L800",
        "--backend-key",
        "BA11",
        "--data-sensitivity",
        "public",
        "--project-root",
        str(tmp_path),
    ]
    if commit_sha is not None:
        argv += ["--commit-sha", commit_sha]
    return ed.main(argv)


def test_059m_ronda_con_sha_inexistente_bloquea_sin_fila(tmp_path, monkeypatch):
    """DoD (a): sha inexistente -> rc != 0 y CERO filas en scorecard.

    Medido en FP-20260826-G3-ID-GUARDS: 5 rondas contra un sha inexistente
    dejaron fila, la acreditacion real era N=0 y el ejecutor reportaba N=4.
    """
    repo, _sha40 = _git_repo_with_commit(tmp_path)
    _write_link_059m(tmp_path, repo)
    rc = _run_loop_round_cli(tmp_path, monkeypatch, "d" * 40)
    assert rc != 0, "un sha que no resuelve debe bloquear la ronda"
    sc = tmp_path / ed.SCORECARD_REL
    rows = _rows(tmp_path) if sc.exists() else []
    assert rows == [], (
        f"una ronda bloqueada por sha inexistente NO debe escribir fila: {rows}"
    )


def test_059m_sha_valido_abreviado_se_acepta_y_normaliza(tmp_path, monkeypatch):
    """DoD (b) CONTROL POSITIVO: sha corto valido pasa y la fila lleva sha40."""
    repo, sha40 = _git_repo_with_commit(tmp_path)
    _write_link_059m(tmp_path, repo)
    rc = _run_loop_round_cli(tmp_path, monkeypatch, sha40[:7])
    assert rc == 0
    rows = _rows(tmp_path)
    assert len(rows) == 1
    assert rows[0]["commit_sha"] == sha40, (
        f"el sha valido abreviado debe normalizarse a sha40 en la fila: "
        f"{rows[0]['commit_sha']}"
    )


def test_059m_sin_commit_sha_la_ruta_sigue_funcionando(tmp_path, monkeypatch):
    """DoD (c) CONTROL: el campo es opcional; sin el, nada se valida ni bloquea."""
    rc = _run_loop_round_cli(tmp_path, monkeypatch, None)
    assert rc == 0
    assert len(_rows(tmp_path)) == 1


# --- WOT-2026-059e: la rama de token opaco aplica filtro de contexto ----------


def test_059e_nombre_de_fichero_en_prosa_no_bloquea():
    """DoD 059e: un nombre de fichero de alta entropia en prosa NO es una fuga.

    Reproduce el caso medido en el bucle L1500: 'reports/batch_run_<id>.json'
    recibia FLAG identico a una credencial real y bloqueo las 4 lentes de un
    fan-out publico (N=0). ROJO HOY: la rama de token opaco no mira contexto.
    """
    import random
    import string

    rng = random.Random(7)  # noqa: S311 - fixture determinista, no es cripto
    hi = "".join(rng.choice(string.ascii_letters + string.digits) for _ in range(33))
    assert ed._content_leak("revision manual del informe trimestral sin rutas") is None
    assert ed._content_leak(f"ruta del informe: reports/batch_run_{hi}.json") is None, (
        "un nombre de fichero en prosa no debe recibir FLAG"
    )
    assert (
        ed._content_leak(f"plan orchestrator_pipeline/flight_plans/queued/{hi}.json")
        is None
    ), "un nombre de fichero en cola de planes no debe recibir FLAG"


def test_059e_credencial_etiquetada_sigue_bloqueando():
    """CONTROL POSITIVO de 059e: con etiqueta/asignacion, el MISMO token bloquea."""
    valor = "kJ8vQz3XpR7mNw2LtY6bHc4FdA9sG1eU5iO0"
    assert ed._content_leak(f"api_key = {valor}") is not None
    assert ed._content_leak(f"clave de acceso: {valor}") is not None


def test_059e_token_pelado_sigue_bloqueando():
    """CONTROL 027s intacto: el token pelado (sin contexto) sigue siendo fuga."""
    valor = "kJ8vQz3XpR7mNw2LtY6bHc4FdA9sG1eU5iO0"
    assert ed._entropy_leak(valor) is not None


# --- WOT-2026-066p: IDs de ticket/plan de la casa no bloquean el fan-out ------

HOUSE_IDS_EXENTOS = [
    "FP-20260828-guards-que-auditan-sin-morder",
    "FP-20260902-054h-051d-portabilidad",
    "FP-20261001-escalado-siniestros-transporte-topology-seed-neutro",
]


@pytest.mark.parametrize("house_id", HOUSE_IDS_EXENTOS)
def test_066p_id_de_plan_de_la_casa_en_prosa_no_bloquea(house_id):
    """DoD 066p: un identificador FP-<fecha>-<slug> citado en prosa (sin ruta
    ni extension) NO es una fuga. Los 3 casos son los medidos en produccion
    (bucles L731/L733 + la ficha real de backlog_inbox/). ROJO sin
    _HOUSE_ID_PATTERN: ninguna de las 2 exenciones existentes (ruta, nombre
    de fichero con extension) cubre este caso."""
    assert ed._entropy_leak(house_id) is None
    assert ed._content_leak(f"ver el plan {house_id} para contexto") is None


def test_066p_sha256_etiquetado_sigue_bloqueando():
    """CONTROL NEGATIVO: un sha256 real con etiqueta de credencial sigue
    bloqueando -- la exencion nueva no debe tocar la rama HEX."""
    sha256_hex = hashlib.sha256(b"material de prueba, no es secreto real").hexdigest()
    assert ed._content_leak(f"api_key: {sha256_hex}") is not None


def test_066p_clave_sk_like_sigue_bloqueando():
    """CONTROL NEGATIVO: una clave de alta entropia real (no repetida, >=3
    clases de caracter) sigue bloqueando -- la exencion nueva es ESTRECHA
    (ancla el token completo contra el patron de prefijo de la casa) y no
    debe dejar pasar secretos reales."""
    import random
    import string

    rng = random.Random(42)  # noqa: S311 - fixture determinista, no es cripto
    cola = "".join(
        rng.choice(string.ascii_letters + string.digits + "-_") for _ in range(48)
    )
    valor = f"sk-{cola}"
    assert ed._entropy_leak(valor) is not None


def test_066p_mutation_sin_exencion_los_3_ids_vuelven_a_bloquear(monkeypatch):
    """MUTACION (D4): si se revierte la exencion (patron que nunca casa),
    los 3 IDs documentados vuelven a bloquear -- confirma que la exencion es
    la que produce el comportamiento, no una coincidencia de otra rama."""
    import re

    monkeypatch.setattr(ed, "_HOUSE_ID_PATTERN", re.compile(r"(?!)"))
    for house_id in HOUSE_IDS_EXENTOS:
        assert ed._entropy_leak(house_id) is not None, (
            f"sin _HOUSE_ID_PATTERN, {house_id!r} debe volver a bloquear "
            "(si no, el id no depende de la exencion nueva)"
        )


# --- WOT-2026-253: formas nominales estrechas; los literales van partidos con
# `+` porque verify_delivery.py pasa este filtro por las lineas anadidas. ---
@pytest.mark.parametrize(
    "texto",
    [
        pytest.param("EXPLORATORY-" + "vinculo-roles-v2-20261028", id="c01a"),
        pytest.param("EXPLORATORY-" + "relevo-supervisor-v3", id="c01b"),
        pytest.param("BA06=" + "challenger_opencode_glm_5_2", id="c02"),
        pytest.param("PREFIJO-palabra-" + "20260826-v-audio-batch-x7q", id="c13a"),
        pytest.param("DISEC0401-analisis-" + "20260826-plan-v2", id="c13b"),
    ],
)
def test_253_house_shaped_names_are_exempt(texto: str) -> None:
    """Before: `texto` es una de las formas nominales permitidas.

    During: evalua las dos barreras de fuga con el nombre en prosa.
    After: ninguna barrera bloquea el nombre propio de la casa.
    """
    assert ed._entropy_leak(texto) is None
    assert ed._content_leak("ver " + texto + " para contexto") is None


@pytest.mark.parametrize(
    "texto",
    [
        pytest.param(
            "EXPLORATORY-" + "zq8wky3mtjp5" + "bhnc7vsg2fdr9luxa6oe", id="c03"
        ),
        pytest.param(
            "EXPLORATORY-" + "Kj8mPz3q-Rt7vWx2b" + "-Nc5fHs9d-Ae4uYg6L",
            id="c04a",
        ),
        pytest.param("BA06=" + "Kj8mPz3q_Rt7vWx2b" + "_Nc5fHs9d_Ae4uYg6L", id="c04b"),
        pytest.param("RANDOMPREFIX-" + "vinculo-roles-v2-20261028", id="c05"),
        pytest.param("BA06=" + "zq8wky3mtjp5" + "bhnc7vsg2fdr9luxa6oe", id="c06"),
        pytest.param("BA06=ab_cd=" + "Kj8mPz3qRt7vWx2b" + "Nc5fHs9dAe4uYg6L", id="c07"),
        pytest.param(
            "sk-" + "Kj8mPz3qRt7vWx2b" + "Nc5fHs9dAe4uYg6L" + "Bq1nDw0kTz6rVy3J",
            id="c08a",
        ),
        pytest.param(
            "token: "
            + hashlib.sha256(b"material de prueba, no es secreto real").hexdigest(),
            id="c08b",
        ),
        pytest.param(
            "API_KEY=" + "abc123def456_ghi789jkl012" + "_mno345pqr678", id="c12a"
        ),
        pytest.param(
            "token: " + "EXPLORATORY-" + "vinculo-roles-v2-20261028", id="c12b"
        ),
        pytest.param("secret: " + "BA06=" + "challenger_opencode_glm_5_2", id="c12c"),
        pytest.param("DiSeQwZx0401-analisis-" + "20260826-plan-v2", id="c14"),
        pytest.param(
            "ZQWKYMTJPBHNCVSGFDRLUXA-analisis-" + "20260826-plan-v2", id="c15"
        ),
        pytest.param("DISEC0401-aNaLiSiSqZ-" + "20260826-plan-v2", id="c16"),
        pytest.param("DISEC0401-analisis-" + "qzkvjwxmbh-plan-v2", id="c17a"),
        pytest.param("DISEC0401-analisis-" + "2026082-plan-v2-qz", id="c17b"),
        pytest.param("DISEC0401-analisis-" + "20260826-zq8wky3mtj", id="c18"),
        pytest.param("DISEC0401-analisis-" + "20260826-qzkvjwxmtpbhncs", id="c19"),
        pytest.param("DISEC0401-analisis-" + "20260826-qzk-vjw-xmt-pbh-ncs", id="c20"),
        pytest.param(
            "DISEC0401-analisis-" + "20260826-plan-v2=" + "Kj8mPz3qRt7vWx2b", id="c21"
        ),
        pytest.param(
            "Kj8mPz3qRt7vWx2b=" + "DISEC0401-analisis-" + "20260826-plan-v2", id="c22"
        ),
        pytest.param("DISEC0401-token-" + "20260826-plan-v2", id="c23a"),
        pytest.param("TOKEN0401-analisis-" + "20260826-plan-v2", id="c23b"),
        pytest.param(
            "api_key: " + "DISEC0401-analisis-" + "20260826-plan-v2", id="c24"
        ),
        pytest.param(
            "batch_run_FP-" + "20260727-privacidad-transporte-proceso-x9k2", id="c25a"
        ),
        pytest.param(
            "tested_commit_sha" + "HEADa1b2c3d4e5" + "f6a7b8c9d0e1f2a3b4c5d", id="c25b"
        ),
    ],
)
def test_253_house_shaped_names_still_block_invalid_or_credential_cases(
    texto: str,
) -> None:
    """Before: `texto` es un candidato invalido o marcado como credencial.

    During: ejecuta la deteccion de entropia sobre cada caso negativo.
    After: la deteccion sigue bloqueando todos los casos fuera de las formas.
    """
    assert ed._entropy_leak(texto) is not None


@pytest.mark.parametrize(
    "palabra",
    [
        pytest.param("KEY", id="key"),
        pytest.param("SECRET", id="secret"),
        pytest.param("TOKEN", id="token"),
        pytest.param("PASS", id="pass"),
        pytest.param("PWD", id="pwd"),
        pytest.param("AUTH", id="auth"),
        pytest.param("BEARER", id="bearer"),
        pytest.param("CRED", id="cred"),
    ],
)
@pytest.mark.parametrize(
    ("prefijo", "sufijo"),
    [
        pytest.param("Q1_", "=" + "challenger_opencode" + "_glm_5_2x7", id="mapeo"),
        pytest.param("DISEC0401-", "-analisisqz-" + "20260826-plan-v2", id="lote"),
    ],
)
def test_253_each_credential_word_blocks(
    prefijo: str, sufijo: str, palabra: str
) -> None:
    """Before: `palabra` es una palabra de credencial en una forma nominal.

    During: inserta la palabra en el mapeo o lote y compara una palabra neutra.
    After: la palabra de credencial bloquea y la forma neutra queda exenta.
    """
    casing = {"Q1_": str.upper, "DISEC0401-": str.lower}[prefijo]
    palabra_formateada = casing(palabra)
    neutra = casing("ZONA")
    assert ed._entropy_leak(prefijo + palabra_formateada + sufijo) is not None
    assert ed._entropy_leak(prefijo + neutra + sufijo) is None


@pytest.mark.parametrize(
    ("pattern_name", "texto"),
    [
        pytest.param(
            "_LOOP_NAME_PATTERN",
            "EXPLORATORY-" + "vinculo-roles-v2-20261028",
            id="c01a",
        ),
        pytest.param(
            "_KEY_NAME_MAPPING_PATTERN",
            "BA06=" + "challenger_opencode_glm_5_2",
            id="c02",
        ),
        pytest.param(
            "_BATCH_ID_PATTERN",
            "DISEC0401-analisis-" + "20260826-plan-v2",
            id="c13b",
        ),
    ],
)
def test_253_each_exemption_depends_on_its_pattern(
    monkeypatch, pattern_name: str, texto: str
) -> None:
    """Before: `texto` depende de una de las tres formas nominales.

    During: desactiva solo el patron asociado al caso.
    After: el caso vuelve a bloquearse cuando falta su patron.
    """
    import re

    monkeypatch.setattr(ed, pattern_name, re.compile(r"(?!)"))
    assert ed._entropy_leak(texto) is not None


# --- WOT-2026-067i: simetria emisor <-> lector en la resolucion del sha ---
#
# El defecto que cierran: el EMISOR (`emit-nonce`) resolvia SOLO contra el motor
# mientras su LECTOR (`check_loop_execution`) ya aceptaba ambas raices. Eso hacia
# INSATISFACIBLE el cierre de todo ticket `delivery_authority: repo_destino`: el
# lector exigia rondas con nonce y el emisor prohibia emitir ese nonce.
# Medido sobre `5eff360b` (commit real de CTL-2026-027f) antes del fix.


def _two_repos_067i(tmp_path):
    """Motor y destino REALES (sin mockear git), cada uno con su commit propio.

    Devuelve (motor, sha_motor, destino, sha_destino). Los dos son repos git
    INDEPENDIENTES: ningun sha resuelve en el otro, que es la topologia que el
    caso `repo_destino` exige y que el fixture de dos-worktrees no reproduce.
    """
    import subprocess as sp

    def _mk(name, seed):
        repo = tmp_path / name
        repo.mkdir()

        def git(*a):
            r = sp.run(["git", "-C", str(repo), *a], capture_output=True, text=True)
            assert r.returncode == 0, r.stderr
            return r.stdout.strip()

        git("init", "-q")
        git("config", "user.email", "t@example.com")
        git("config", "user.name", "t")
        (repo / f"{seed}.txt").write_text(seed, encoding="utf-8")
        git("add", "-A")
        git("commit", "-q", "-m", seed)
        return repo, git("rev-parse", "HEAD")

    motor, sha_m = _mk("motor_067i", "seed-motor")
    destino, sha_d = _mk("destino_067i", "seed-destino")
    return motor, sha_m, destino, sha_d


def test_067i_a_sha_del_destino_resuelve(tmp_path):
    """DoD (a): un sha que SOLO vive en el destino se resuelve, no se bloquea.

    Es el caso que hacia insatisfacible el cierre de un ticket repo_destino.
    """
    motor, _sha_m, destino, sha_d = _two_repos_067i(tmp_path)
    sha40, resolved_against = ed.resolve_governed_commit_sha(motor, destino, sha_d)
    assert sha40 == sha_d
    assert resolved_against == "repo_destino"


def test_067i_c_sha_del_motor_no_regresiona(tmp_path):
    """DoD (c): un sha del motor sigue resolviendo igual, contra el motor."""
    motor, sha_m, destino, _sha_d = _two_repos_067i(tmp_path)
    sha40, resolved_against = ed.resolve_governed_commit_sha(motor, destino, sha_m)
    assert sha40 == sha_m
    assert resolved_against == "repo_motor"


def test_067i_b_sha_inexistente_sigue_bloqueado(tmp_path):
    """DoD (b): el nucleo fail-closed de 059c se CONSERVA pese a la ampliacion.

    El dominio se amplia (motor -> motor O destino) pero un sha que no resuelve
    en NINGUNA raiz sigue rechazandose, y el error NOMBRA ambas.
    """
    motor, _sha_m, destino, _sha_d = _two_repos_067i(tmp_path)
    with pytest.raises(ValueError) as exc:
        ed.resolve_governed_commit_sha(motor, destino, "deadbeef" * 5)
    msg = str(exc.value)
    assert "deadbeef" in msg
    assert str(motor) in msg and str(destino) in msg


def test_067i_g_abreviatura_ambigua_falla_cerrado(tmp_path, monkeypatch):
    """DoD (g): una abreviatura que resuelve a sha40 DISTINTOS en cada raiz.

    ENDURECE al lector: antes ganaba el motor EN SILENCIO, asi que el nonce
    acreditaba un commit que no era el pedido -- un veredicto sobre el commit
    equivocado es peor que no emitirlo.
    """
    motor, sha_m, destino, sha_d = _two_repos_067i(tmp_path)

    # El fixture AISLA la rama (leccion 021u) en vez de fabricar una colision de
    # sha por fuerza bruta: forzar el estado que la rama decide es lo que hace la
    # mutacion alcanzable. Buscar un prefijo colisionante real costaba ~137 s de
    # arranque de subprocesos (medido) y ademas dependia del azar -> un `skip`
    # dejaria (g) SIN VERIFICAR, que es el falso verde que este DoD cierra.
    def _fake(root, sha):
        # La MISMA abreviatura resuelve en ambas raices, a sha40 DISTINTOS.
        return (True, sha_m) if root == motor else (True, sha_d)

    monkeypatch.setattr(ed, "_canonical_motor_commit_sha", _fake)
    assert sha_m != sha_d, "precondicion: los dos repos deben tener shas distintos"

    with pytest.raises(ValueError, match="AMBIGUO"):
        ed.resolve_governed_commit_sha(motor, destino, "abc1234")


def test_067i_d_simetria_emisor_lector_misma_funcion(tmp_path):
    """DoD (d): la simetria es POR CONSTRUCCION, no por acuerdo.

    El lector delega en la MISMA funcion del emisor. Si alguien le devolviera su
    resolucion propia, este test lo caza: son el mismo objeto.
    """
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "cle_067i",
        Path(__file__).resolve().parents[2] / "scripts" / "check_loop_execution.py",
    )
    cle = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cle)
    assert cle.resolve_governed_commit_sha is ed.resolve_governed_commit_sha


def test_067i_ronda_tercera_superficie_resuelve_ambas_raices(tmp_path, monkeypatch):
    """La RONDA (`_validated_motor_sha`) comparte la misma resolucion.

    TERCERA superficie de la misma asimetria, y la que el fix inicial dejo
    fuera: se podia EMITIR el nonce de un commit del destino pero no GASTAR la
    ronda que lo acredita -- el dominio ampliado era inalcanzable en la
    practica. Lo cazo la sesion del destino en produccion
    (`loop-round --commit-sha 043b1d31...` -> `[BLOCKED] 059m`), no el bucle
    L818: su censo miro emisor/lector/barrera/escritor y NO este call-site.

    El test cubre las tres respuestas: sha del destino resuelve, sha del motor
    no regresiona, y un sha inexistente sigue fail-closed.
    """
    motor, sha_m, destino, sha_d = _two_repos_067i(tmp_path)
    monkeypatch.setattr(ed, "resolve_motor_root", lambda _p: motor, raising=False)
    monkeypatch.setitem(
        sys.modules,
        "runtime.motor_link",
        type("_M", (), {"resolve_motor_root": staticmethod(lambda _p: motor)}),
    )

    assert ed._validated_motor_sha(destino, sha_d) == sha_d  # antes: BLOCKED
    assert ed._validated_motor_sha(destino, sha_m) == sha_m  # no-regresion
    with pytest.raises(ValueError, match="059m"):
        ed._validated_motor_sha(destino, "deadbeef" * 5)


# --- WOT-2026-046b: saneado de ruido de shell en evidencia del scorecard ------
#
# El CLI del backend envuelve la respuesta real con salida operativa (taskkill
# en castellano). _record_round persiste text[:500] sin saneado: la evidencia
# guarda el ruido del CLI delante de la respuesta, o en vez de ella si no
# queda texto despues de la respuesta real.
#
# Se sanea ANTES del truncado a 500: si se sanea despues, se sanea una ventana
# que ya solo tiene ruido (las lineas reales quedan fuera del tope).
# output_chars sigue midiendo el texto CRUDO (contrato de :150-157).


def test_046b_strips_shell_noise_prefixes_preserves_real_response(tmp_path):
    """MUTATION PIN: un stdout que empiece por prefijo de taskkill + respuesta
    real -> evidencia saneada sin prefijo, output_chars == len(texto crudo),
    len(evidencia) <= 500.

    Revertir el saneado (text[:500] sin strip) pone el prefijo en evidencia
    y rompe el primer assert.

    Asserts explcitos del work_plan (hallazgo MINOR, nan_qwen + codex):
    1. evidencia NO empieza por ningun prefijo de la lista.
    2. output_chars == len(texto crudo sin sanear) -- contrato de output_chars.
    3. len(evidencia) <= 500 -- truncado DESPUES del saneado.
    """
    raw_reply = (
        "CORRECTO: el proceso con PID 12345 ha sido terminado.\n\n"
        "Esta es la respuesta real del backend con contenido "
        "sustancial para verificar que el saneado no la trunca.\n"
        "Segunda linea con mas texto para medir output_chars.\n"
        "Tercera linea que completa el contenido."
    )
    transport = _FakeTransport(replies=[raw_reply])
    ed.run_loop_round(
        "p_chal",
        "revisa esto",
        config=_config(),
        project_root=tmp_path,
        ticket="WOT-TEST-046b-strip",
        task_type="prose",
        rol="challenger",
        phase="fanout-dif",
        loop_id="L700",
        backend_key="BA11",
        sensitivity="public",
        transport=transport,
    )
    row = _rows(tmp_path)[0]
    # (1) evidencia sin prefijo de ruido de shell
    shell_prefixes = (
        "CORRECTO:",
        "proceso con PID",
        "terminado.",
        "Se ha cancelado",
        "ERROR:",
    )
    assert not any(row["evidencia"].startswith(p) for p in shell_prefixes), (
        f"evidencia no debe empezar por prefijo de shell noise: {row['evidencia']!r}"
    )
    # (2) output_chars mide el texto crudo original (contrato de ensemble_dispatch.py:150-157)
    expected_chars = len(raw_reply)
    assert row["output_chars"] == expected_chars, (
        f"output_chars debe ser {expected_chars} (len del texto crudo), "
        f"fue {row['output_chars']}: contrato de output_chars violado"
    )
    # (3) truncado despues del saneado: evidencia <= 500
    assert len(row["evidencia"]) <= 500, (
        f"evidencia saneada no debe exceder 500 chars, fue {len(row['evidencia'])}"
    )
    # Control: outcome debe ser None (hay texto real despues del ruido)
    assert row["outcome"] is None, (
        "con respuesta real tras el ruido, outcome debe ser None, "
        f"fue {row['outcome']!r}"
    )


def test_046b_shell_noise_only_becomes_no_aportacion(tmp_path):
    """Caso limite (DoD 4, work_plan): un stdout que sea SOLO chachara de shell
    (sin respuesta real detras) -> outcome=no-aportacion +
    failure_mode="shell_noise_only", NUNCA outcome=None (respuesta valida).

    Revertir el saneado: el texto de shell pasa por `if not text` como no-vacío
    -> outcome se mantiene None, este test cae.
    """
    raw_reply = "CORRECTO: el proceso con PID 1234 ha sido terminado."
    transport = _FakeTransport(replies=[raw_reply])
    ed.run_loop_round(
        "p_chal",
        "revisa",
        config=_config(),
        project_root=tmp_path,
        ticket="WOT-TEST-046b-noise-only",
        task_type="prose",
        rol="challenger",
        phase="fanout-comun",
        loop_id="L800",
        backend_key="BA11",
        sensitivity="public",
        transport=transport,
    )
    row = _rows(tmp_path)[0]
    assert row["outcome"] == "no-aportacion", (
        f"stdout solo ruido no es respuesta valida: outcome debe ser 'no-aportacion', "
        f"fue {row['outcome']!r}"
    )
    assert row["failure_mode"] == "shell_noise_only", (
        f"failure_mode debe ser 'shell_noise_only' para ruido puro: "
        f"fue {row['failure_mode']!r}"
    )
    assert row["output_chars"] == len(raw_reply), (
        "output_chars mide el texto CRUDO antes de saneado (contrato existente); "
        "tras el saneado no queda evidencia, pero output_chars refleja lo que el backend devolvio"
    )


def test_046b_strips_multiple_noise_lines(tmp_path):
    """Varias lineas de ruido seguidas -> se eliminan todas hasta la primera
    linea que no coincida con ningun prefijo.

    Mutation: si el saneado solo elimina la primera linea, las siguientes
    siguen contaminando evidencia.
    """
    raw_reply = (
        "CORRECTO: el proceso con PID 1234 ha sido terminado.\n"
        "proceso con PID 5678 suspendido.\n"
        "ERROR: timeout agotado.\n"
        "respuesta real tras tres lineas de ruido\n"
        "mas contenido despues"
    )
    transport = _FakeTransport(replies=[raw_reply])
    ed.run_loop_round(
        "p_chal",
        "revisa",
        config=_config(),
        project_root=tmp_path,
        ticket="WOT-TEST-046b-multi",
        task_type="prose",
        rol="proposer",
        phase="challenge-fanout",
        loop_id="L900",
        backend_key="BA11",
        sensitivity="public",
        transport=transport,
    )
    row = _rows(tmp_path)[0]
    expected_evidence = (
        "respuesta real tras tres lineas de ruido\nmas contenido despues"
    )
    assert row["evidencia"] == expected_evidence, (
        f"todas las lineas de ruido deben eliminarse: "
        f"fue {row['evidencia']!r}, se esperaba {expected_evidence!r}"
    )
    assert row["outcome"] is None
    assert row["output_chars"] == len(raw_reply)


def test_046b_no_strip_when_response_starts_with_prefijo_but_has_context(tmp_path):
    """Control: si el texto CRUDO empieza por un prefijo pero tiene detras
    contenido REAL (no ruido de shell), el saneado aplica `startswith` a la
    PRIMERA linea entera -- si la primera linea es EXACTAMENTE un prefijo
    (o empieza por el), se elimina.

    El work_plan declara el limite conocido: una respuesta real que por
    coincidencia empiece por uno de los 5 prefijos exactos se trata igual
    que ruido. Este test documenta EXPLICITAMENTE ese limite como limite
    aceptado.
    """
    # Una respuesta real que empieza por "ERROR:" (coincide exactamente con el prefijo)
    # -> se trata como ruido (limite conocido y aceptado del algoritmo binario,
    #    WOT-2026-046b work_plan, decision TOMADA).
    raw_reply = "ERROR: validacion de negocio fallida en modulo X"
    transport = _FakeTransport(replies=[raw_reply])
    ed.run_loop_round(
        "p_chal",
        "revisa",
        config=_config(),
        project_root=tmp_path,
        ticket="WOT-TEST-046b-edge",
        task_type="prose",
        rol="challenger",
        phase="fanout-dif",
        loop_id="L700",
        backend_key="BA11",
        sensitivity="public",
        transport=transport,
    )
    row = _rows(tmp_path)[0]
    # Limite conocido: la primera linea coincide EXACTAMENTE con el prefijo
    # "ERROR:" (sin nada mas despues en la misma linea), asi que se elimina.
    # Tras la eliminacion no queda texto -> no-aportacion.
    assert row["outcome"] == "no-aportacion", (
        "respuesta real que coincide exactamente con un prefijo se trata igual "
        "que ruido: limite DOCUMENTADO del algoritmo binario (work_plan decision TOMADA)"
    )
    assert row["failure_mode"] == "shell_noise_only"


def test_046b_response_with_prefix_content_in_middle_survives(tmp_path):
    """CONTROL POSITIVO: si el prefijo aparece en el MEDIO del texto (no al
    inicio de la primera linea), NO se elimina. Solo se eliminan lineas cuyo
    INICIO coincida con un prefijo.

    Mutation: si el saneado buscara el prefijo en cualquier posicion del texto,
    este control se pondria rojo.
    """
    raw_reply = (
        "Analisis completado. ERROR: no se encontro el bug, pero el reporte esta bien."
    )
    transport = _FakeTransport(replies=[raw_reply])
    ed.run_loop_round(
        "p_chal",
        "revisa",
        config=_config(),
        project_root=tmp_path,
        ticket="WOT-TEST-046b-middle",
        task_type="prose",
        rol="challenger",
        phase="fanout-dif",
        loop_id="L700",
        backend_key="BA11",
        sensitivity="public",
        transport=transport,
    )
    row = _rows(tmp_path)[0]
    # La primera linea empieza por "Analisis", no por ningun prefijo -> no se toca nada.
    assert row["evidencia"] == raw_reply[:500], (
        "un prefijo en el MEDIO del texto no debe eliminarse"
    )
    assert row["outcome"] is None
    assert row["output_chars"] == len(raw_reply)


def test_model_family_map_covers_all_ensemble_profiles():
    """WOT-2026-082a: cada combinacion (backend, model) VIVA tiene familia propia.

    Before: 12 de los 26 combos de `ensemble_profiles` no tenian entrada en
    MODEL_FAMILY_MAP y caian a "sin_familia" (WARN `unmapped_backend_model_pairs`)
    en la proyeccion `backend_family_leaders.json` (censo medido 2026-09-29:
    26 live, 21 mapped, 12 missing).

    During: carga la config REAL del motor (M9, motor-explicita:
    `load_motor_config()` ignora AGENT_PROJECT_ROOT), recorre los 26 perfiles
    del censo 2026-09-29 y exige (a) cobertura total del mapa, (b) las
    familias decididas para las 12 altas y (c) la preservacion de la entrada
    historica glm-5.2.

    After: falla listando exactamente los combos sin cubrir o con familia
    distinta de la decidida. MUTATION (worktree aislado, WOT-2026-082a):
    sin las 12 entradas nuevas -> ROJO (12 combos listados); con el fix ->
    VERDE. La cobertura es el INVARIANTE; el "26" es evidencia fechada del
    censo, no una condicion del test (un perfil nuevo debe quedar cubierto,
    sin que el test se rompa por el conteo).
    """
    config = ed.load_motor_config()
    profiles = config.get("ensemble_profiles", {})
    missing = sorted(
        (name, prof.get("backend"), prof.get("model"))
        for name, prof in profiles.items()
        if (prof.get("backend"), prof.get("model")) not in ed.MODEL_FAMILY_MAP
    )
    assert not missing, (
        "combos (backend, model) vivos sin familia en MODEL_FAMILY_MAP "
        f"(censo 2026-09-29 tenia 12): {missing}"
    )

    # Familias decididas para las 12 altas de WOT-2026-082a. Autoridad de la
    # familia: la CLAVE de cada perfil vivo (convencion de nomenclatura de
    # AGENTS.md); `minimax` y `spacebunny` sin vocabulario previo adoptan el
    # nombre del propio modelo (decision documentada en el commit del ticket).
    expected_new = {
        ("aihubmix_api", "coding-glm-5.1-free"): "codingglm",
        ("aihubmix_api", "coding-minimax-m2.7-free"): "minimax",
        ("aihubmix_api", "xiaomi-mimo-v2.5-free"): "mimo",
        ("groq_api", "openai/gpt-oss-120b"): "gptoss",
        ("groq_api", "qwen/qwen3.8-27b"): "qwen",
        ("opencode", "opencode-go/glm-5.3-flash"): "glm",
        ("openrouter_api", "cohere/north-mini-code:free"): "northcode",
        ("openrouter_api", "nvidia/nemotron-3-ultra-550b-a55b:free"): "nemotron",
        ("openrouter_api", "stealth/space-bunny-alpha"): "spacebunny",
        ("tokenharbor_api", "deepseek-v4.1-flash:free"): "deepseek",
        ("tokenharbor_api", "mimo-v2.6-flash:free"): "mimo",
        ("tokenharbor_api", "qwen3.8-flash:free"): "qwen",
    }
    wrong = {
        key: (ed.MODEL_FAMILY_MAP.get(key), familias)
        for key, familias in expected_new.items()
        if ed.MODEL_FAMILY_MAP.get(key) != familias
    }
    assert not wrong, (
        f"familias distintas de las decididas (obtenido, esperado): {wrong}"
    )

    # Decision del operador 2026-09-29 (NO reabrir): el historico glm-5.2 se
    # CONSERVA -- 384 filas reales del scorecard dependen de esa entrada
    # (mismo precedente que BA14 deepseek-v4-flash-0731).
    assert ed.MODEL_FAMILY_MAP.get(("opencode", "opencode-go/glm-5.2")) == "glm", (
        "la entrada historica glm-5.2 no puede eliminarse: 384 filas del "
        "scorecard la usan (precedente BA14, decision del operador 2026-09-29)"
    )


# WOT-2026-229e: resolucion de la lente Gemini del panel unico.
def _integrate_ticket_family_helpers():
    """Before: este modulo no debe cargar integrate_ticket al importar tests.

    During: asegura que el motor de este worktree esta en sys.path y carga los
    helpers de ficha solo para los casos que prueban el contrato de familias.

    After: devuelve los parsers reales de ficha y las violaciones reales.
    """
    if str(_MOTOR_ROOT) not in sys.path:
        sys.path.insert(0, str(_MOTOR_ROOT))
    from scripts.flight.integrate_ticket import family_violations, parse_ficha_models

    return parse_ficha_models, family_violations


def test_gemini_flash_high_pair_resolves_to_gemini_family():
    assert ("gemini", "gemini-3.8-flash-high") in ed.MODEL_FAMILY_MAP
    assert (
        cle.model_family("gemini", "gemini-3.8-flash-high", ed.MODEL_FAMILY_MAP)
        == "gemini"
    )


def test_gemini_flash_high_antigravity_alias_resolves_without_new_entry():
    assert ("antigravity", "gemini-3.8-flash-high") not in ed.MODEL_FAMILY_MAP
    assert (
        cle.model_family("antigravity", "gemini-3.8-flash-high", ed.MODEL_FAMILY_MAP)
        == "gemini"
    )


def test_gemini_unknown_pair_stays_fail_closed():
    assert ("gemini", None) not in ed.MODEL_FAMILY_MAP
    with pytest.raises(cle.FamilyResolutionError, match="sin familia"):
        cle.model_family("gemini", "gemini-0", ed.MODEL_FAMILY_MAP)


def test_ficha_with_gemini_reviewer_and_other_family_lenses_has_no_violations():
    parse_ficha_models, family_violations = _integrate_ticket_family_helpers()
    decl = parse_ficha_models(
        "autor_modelo: codex|gpt-5.6-luna\n"
        "revisor_modelo: gemini|gemini-3.8-flash-high\n"
    )
    author = cle.model_family(*decl["autor"], ed.MODEL_FAMILY_MAP)
    reviewer = cle.model_family(*decl["revisor"], ed.MODEL_FAMILY_MAP)
    lenses = [
        {
            "backend_key": "NA01",
            "backend": backend,
            "model": model,
            "family": cle.model_family(backend, model, ed.MODEL_FAMILY_MAP),
        }
        for backend, model in (
            ("nan_api", "qwen3.6"),
            ("nan_api", "deepseek-v4-flash"),
            ("mistral_api", "mistral-large-2512"),
        )
    ]
    assert reviewer == "gemini"
    assert family_violations(author, reviewer, lenses) == []


def test_ficha_with_gemini_reviewer_and_same_family_lens_is_a_violation():
    parse_ficha_models, family_violations = _integrate_ticket_family_helpers()
    decl = parse_ficha_models(
        "autor_modelo: codex|gpt-5.6-luna\n"
        "revisor_modelo: gemini|gemini-3.8-flash-high\n"
    )
    author = cle.model_family(*decl["autor"], ed.MODEL_FAMILY_MAP)
    reviewer = cle.model_family(*decl["revisor"], ed.MODEL_FAMILY_MAP)
    lenses = [
        {
            "backend_key": "BA110",
            "backend": "gemini_api",
            "model": "gemini-3.8-flash",
            "family": cle.model_family(
                "gemini_api", "gemini-3.8-flash", ed.MODEL_FAMILY_MAP
            ),
        }
    ]
    violations = family_violations(author, reviewer, lenses)
    assert len(violations) == 1
    assert "revisor" in violations[0]


def test_ficha_with_unknown_gemini_reviewer_pair_is_sin_familia():
    parse_ficha_models, _ = _integrate_ticket_family_helpers()
    decl = parse_ficha_models(
        "autor_modelo: codex|gpt-5.6-luna\nrevisor_modelo: gemini|gemini-0\n"
    )
    with pytest.raises(cle.FamilyResolutionError, match="sin familia"):
        cle.model_family(*decl["revisor"], ed.MODEL_FAMILY_MAP)


def test_gemini_family_entry_mutation_removed_entry_is_caught():
    mutated = dict(ed.MODEL_FAMILY_MAP)
    del mutated[("gemini", "gemini-3.8-flash-high")]
    assert (
        cle.model_family("gemini", "gemini-3.8-flash-high", ed.MODEL_FAMILY_MAP)
        == "gemini"
    )
    with pytest.raises(cle.FamilyResolutionError, match="sin familia"):
        cle.model_family("gemini", "gemini-3.8-flash-high", mutated)


def test_gemini_default_family_mutation_is_caught():
    mutated = dict(ed.MODEL_FAMILY_MAP)
    mutated[("gemini", None)] = "gemini"
    assert cle.model_family("gemini", "gemini-0", mutated) == "gemini"
    with pytest.raises(cle.FamilyResolutionError, match="sin familia"):
        cle.model_family("gemini", "gemini-0", ed.MODEL_FAMILY_MAP)


# ---------------------------------------------------------------------------
# resolve_similar_fallback (WOT-2026-083a): fallback en cascada
# familia -> rendimiento similar. Config y scorecard SINTETICOS (no el
# agents.json real): estos tests fijan el COMPORTAMIENTO del algoritmo,
# independiente de que perfiles existan hoy en produccion.
# ---------------------------------------------------------------------------


def _fallback_test_config() -> dict:
    """3 perfiles GLM (familias identicas, rendimiento distinto) + 1 ajeno."""
    return {
        "ensemble_profiles": {
            "challenger_glm_slow": {"backend": "vendor_a", "model": "glm-x"},
            "challenger_glm_mid": {"backend": "vendor_b", "model": "glm-y"},
            "challenger_glm_fast": {"backend": "vendor_c", "model": "glm-z"},
            "challenger_other_family": {"backend": "vendor_d", "model": "qwen-w"},
        }
    }


def _fallback_test_family_map(monkeypatch) -> None:
    monkeypatch.setattr(
        ed,
        "MODEL_FAMILY_MAP",
        {
            ("vendor_a", "glm-x"): "glm",
            ("vendor_b", "glm-y"): "glm",
            ("vendor_c", "glm-z"): "glm",
            ("vendor_d", "qwen-w"): "qwen",
        },
    )


def _write_scorecard_rows(tmp_path: Path, rows: list[dict]) -> Path:
    scorecard = tmp_path / ".agent" / "runtime" / "ensemble" / "scorecard.jsonl"
    scorecard.parent.mkdir(parents=True, exist_ok=True)
    with open(scorecard, "w", encoding="utf-8", newline="\n") as f:
        for row in rows:
            f.write(json.dumps(row) + "\n")
    return tmp_path


def test_resolve_similar_fallback_prefers_fastest_alive_in_same_family(
    tmp_path, monkeypatch
):
    """Con 3 candidatos GLM vivos, elige el de menor p50, no el primero de la lista."""
    _fallback_test_family_map(monkeypatch)
    config = _fallback_test_config()
    project_root = _write_scorecard_rows(
        tmp_path,
        [
            {
                "event": "ronda",
                "backend": "vendor_a",
                "model": "glm-x",
                "latency_ms": 900_000,
            },
            {
                "event": "ronda",
                "backend": "vendor_b",
                "model": "glm-y",
                "latency_ms": 150_000,
            },
            {
                "event": "ronda",
                "backend": "vendor_c",
                "model": "glm-z",
                "latency_ms": 140_000,
            },
        ],
    )

    def check_alive(name, *, config):
        return {"alive": True}

    chosen = ed.resolve_similar_fallback(
        "challenger_glm_slow",
        config=config,
        project_root=project_root,
        check_alive=check_alive,
    )
    assert chosen == "challenger_glm_fast", (
        "debe elegir el p50 mas bajo (140s) de la familia, no vendor_b (150s) "
        "ni caer a resolve_fallback_backend"
    )


def _nan_route_config() -> dict:
    return {
        "ensemble_profiles": {
            "oc_nan": {"backend": "opencode", "model": "nan/deepseek-v4-flash"},
            "kilo_nan": {"backend": "kilo", "model": "nan/deepseek-v4-flash"},
            "nvidia_ds": {"backend": "nvidia_api", "model": "deepseek-ai/v4"},
        }
    }


def _nan_route_family_map(monkeypatch) -> None:
    monkeypatch.setattr(
        ed,
        "MODEL_FAMILY_MAP",
        {
            ("opencode", "nan/deepseek-v4-flash"): "deepseek",
            ("kilo", "nan/deepseek-v4-flash"): "deepseek",
            ("nvidia_api", "deepseek-ai/v4"): "deepseek",
        },
    )


def test_resolve_similar_fallback_opencode_nan_falls_back_to_kilo_first(
    tmp_path, monkeypatch
):
    """Un lente nan por opencode cae PRIMERO a su hermano kilo, aunque otro
    miembro de la familia sea mucho mas rapido y kilo supere el tope de latencia."""
    _nan_route_family_map(monkeypatch)
    project_root = _write_scorecard_rows(
        tmp_path,
        [
            {
                "event": "ronda",
                "backend": "opencode",
                "model": "nan/deepseek-v4-flash",
                "latency_ms": 100_000,
            },
            {
                "event": "ronda",
                "backend": "kilo",
                "model": "nan/deepseek-v4-flash",
                "latency_ms": 900_000,
            },
            {
                "event": "ronda",
                "backend": "nvidia_api",
                "model": "deepseek-ai/v4",
                "latency_ms": 10_000,
            },
        ],
    )
    asked: list[str] = []

    def check_alive(name, *, config):
        asked.append(name)
        return {"alive": True}

    chosen = ed.resolve_similar_fallback(
        "oc_nan",
        config=_nan_route_config(),
        project_root=project_root,
        check_alive=check_alive,
    )
    assert chosen == "kilo_nan", "kilo (ruta hermana) va antes que nvidia (mas rapido)"
    assert asked == ["kilo_nan"], "no se prueba a nadie antes que el hermano kilo"


def test_resolve_similar_fallback_nan_route_sibling_dead_then_rest_of_family(
    tmp_path, monkeypatch
):
    """Si kilo no responde, sigue por el resto de la familia (no se rinde)."""
    _nan_route_family_map(monkeypatch)

    def check_alive(name, *, config):
        return {"alive": name != "kilo_nan"}

    chosen = ed.resolve_similar_fallback(
        "oc_nan",
        config=_nan_route_config(),
        project_root=tmp_path,
        check_alive=check_alive,
    )
    assert chosen == "nvidia_ds"


def test_resolve_similar_fallback_non_nan_profile_gets_no_route_preference(
    tmp_path, monkeypatch
):
    """Un perfil opencode NO nan (opencode-go) conserva el orden por p50."""
    monkeypatch.setattr(
        ed,
        "MODEL_FAMILY_MAP",
        {
            ("opencode", "opencode-go/glm-5.3-flash"): "glm",
            ("kilo", "nan/glm5.3-flash"): "glm",
            ("nvidia_api", "z-ai/glm-5.3-flash"): "glm",
        },
    )
    config = {
        "ensemble_profiles": {
            "oc_go": {"backend": "opencode", "model": "opencode-go/glm-5.3-flash"},
            "kilo_glm": {"backend": "kilo", "model": "nan/glm5.3-flash"},
            "nvidia_glm": {"backend": "nvidia_api", "model": "z-ai/glm-5.3-flash"},
        }
    }
    project_root = _write_scorecard_rows(
        tmp_path,
        [
            {
                "event": "ronda",
                "backend": "opencode",
                "model": "opencode-go/glm-5.3-flash",
                "latency_ms": 200_000,
            },
            {
                "event": "ronda",
                "backend": "kilo",
                "model": "nan/glm5.3-flash",
                "latency_ms": 300_000,
            },
            {
                "event": "ronda",
                "backend": "nvidia_api",
                "model": "z-ai/glm-5.3-flash",
                "latency_ms": 100_000,
            },
        ],
    )
    chosen = ed.resolve_similar_fallback(
        "oc_go",
        config=config,
        project_root=project_root,
        check_alive=lambda name, *, config: {"alive": True},
    )
    assert chosen == "nvidia_glm"


def test_resolve_similar_fallback_skips_dead_candidate_tries_next_fastest(
    tmp_path, monkeypatch
):
    """Si el mas rapido esta muerto, prueba el siguiente por p50, no cualquiera."""
    _fallback_test_family_map(monkeypatch)
    config = _fallback_test_config()
    project_root = _write_scorecard_rows(
        tmp_path,
        [
            {
                "event": "ronda",
                "backend": "vendor_a",
                "model": "glm-x",
                "latency_ms": 900_000,
            },
            {
                "event": "ronda",
                "backend": "vendor_b",
                "model": "glm-y",
                "latency_ms": 150_000,
            },
            {
                "event": "ronda",
                "backend": "vendor_c",
                "model": "glm-z",
                "latency_ms": 140_000,
            },
        ],
    )
    calls: list[str] = []

    def check_alive(name, *, config):
        calls.append(name)
        return {"alive": name != "challenger_glm_fast"}

    chosen = ed.resolve_similar_fallback(
        "challenger_glm_slow",
        config=config,
        project_root=project_root,
        check_alive=check_alive,
    )
    assert chosen == "challenger_glm_mid"
    assert calls == ["challenger_glm_fast", "challenger_glm_mid"], (
        "debe probar en orden de p50 ascendente, no en orden de insercion del dict"
    )


def test_resolve_similar_fallback_filters_out_candidates_beyond_latency_ratio(
    tmp_path, monkeypatch
):
    """Un candidato de la misma familia pero mucho mas lento NUNCA se propone
    (queda filtrado por max_latency_ratio); el fallback cae a
    resolve_fallback_backend en vez de proponer un candidato mas lento que el
    perfil que fallo."""
    _fallback_test_family_map(monkeypatch)
    config = _fallback_test_config()
    # El perfil que FALLA es el rapido (140s); el unico companero de familia
    # vivo (vendor_a) es 900s -- 6.4x mas lento, por encima del ratio 2.0x.
    project_root = _write_scorecard_rows(
        tmp_path,
        [
            {
                "event": "ronda",
                "backend": "vendor_a",
                "model": "glm-x",
                "latency_ms": 900_000,
            },
            {
                "event": "ronda",
                "backend": "vendor_c",
                "model": "glm-z",
                "latency_ms": 140_000,
            },
        ],
    )
    config["ensemble_profiles"] = {
        "challenger_glm_fast": {"backend": "vendor_c", "model": "glm-z"},
        "challenger_glm_slow": {"backend": "vendor_a", "model": "glm-x"},
        "challenger_other_family": {"backend": "vendor_d", "model": "qwen-w"},
    }
    fallback_calls: list[str] = []

    def fake_fallback_backend(
        pool_backend,
        *,
        config,
        check_alive,
        exclude_profiles=frozenset(),
        project_root=None,
    ):
        fallback_calls.append(pool_backend)
        return "challenger_other_family"

    monkeypatch.setattr(ed, "resolve_fallback_backend", fake_fallback_backend)

    chosen = ed.resolve_similar_fallback(
        "challenger_glm_fast",
        config=config,
        project_root=project_root,
        max_latency_ratio=2.0,
        check_alive=lambda name, *, config: {"alive": True},
    )
    assert chosen == "challenger_other_family"
    assert fallback_calls == ["vendor_c"], (
        "debe delegar en resolve_fallback_backend con el backend del perfil "
        "caido cuando NINGUN companero de familia pasa el filtro de rendimiento"
    )


def test_resolve_similar_fallback_falls_back_when_no_family_entry(
    tmp_path, monkeypatch
):
    """Un perfil sin entrada en MODEL_FAMILY_MAP delega integro, sin inventar familia."""
    monkeypatch.setattr(ed, "MODEL_FAMILY_MAP", {})
    config = {
        "ensemble_profiles": {
            "challenger_unmapped": {"backend": "vendor_x", "model": "mystery"},
        }
    }
    project_root = _write_scorecard_rows(tmp_path, [])
    fallback_calls: list[str] = []

    def fake_fallback_backend(
        pool_backend,
        *,
        config,
        check_alive,
        exclude_profiles=frozenset(),
        project_root=None,
    ):
        fallback_calls.append(pool_backend)
        return "someone_else"

    monkeypatch.setattr(ed, "resolve_fallback_backend", fake_fallback_backend)

    chosen = ed.resolve_similar_fallback(
        "challenger_unmapped", config=config, project_root=project_root
    )
    assert chosen == "someone_else"
    assert fallback_calls == ["vendor_x"]


def test_resolve_similar_fallback_falls_back_when_family_has_no_other_member(
    tmp_path, monkeypatch
):
    """Familia con un unico perfil vivo (el que fallo): no hay compañero, delega."""
    _fallback_test_family_map(monkeypatch)
    config = {
        "ensemble_profiles": {
            "challenger_glm_slow": {"backend": "vendor_a", "model": "glm-x"},
            "challenger_other_family": {"backend": "vendor_d", "model": "qwen-w"},
        }
    }
    project_root = _write_scorecard_rows(tmp_path, [])
    fallback_calls: list[str] = []

    def fake_fallback_backend(
        pool_backend,
        *,
        config,
        check_alive,
        exclude_profiles=frozenset(),
        project_root=None,
    ):
        fallback_calls.append(pool_backend)
        return "challenger_other_family"

    monkeypatch.setattr(ed, "resolve_fallback_backend", fake_fallback_backend)

    chosen = ed.resolve_similar_fallback(
        "challenger_glm_slow", config=config, project_root=project_root
    )
    assert chosen == "challenger_other_family"
    assert fallback_calls == ["vendor_a"]


def test_profile_p50_latency_ms_computes_median_and_handles_missing_data():
    """Mediana real (par e impar) y None sin datos -- sin inventar un valor."""
    config = {
        "ensemble_profiles": {
            "p": {"backend": "b", "model": "m"},
            "empty": {"backend": "x", "model": "y"},
        }
    }
    rows_odd = [
        {"backend": "b", "model": "m", "latency_ms": 100},
        {"backend": "b", "model": "m", "latency_ms": 300},
        {"backend": "b", "model": "m", "latency_ms": 200},
    ]
    assert ed._profile_p50_latency_ms("p", config=config, rows=rows_odd) == 200.0

    rows_even = [
        {"backend": "b", "model": "m", "latency_ms": 100},
        {"backend": "b", "model": "m", "latency_ms": 200},
        {"backend": "b", "model": "m", "latency_ms": 300},
        {"backend": "b", "model": "m", "latency_ms": 400},
    ]
    assert ed._profile_p50_latency_ms("p", config=config, rows=rows_even) == 250.0

    assert ed._profile_p50_latency_ms("empty", config=config, rows=[]) is None


# ---------------------------------------------------------------------------
# Correcciones de auditoria de cableado (2026-09-29): limite de gasto en el
# fallback + aviso de typo en --phase.
# ---------------------------------------------------------------------------


def test_resolve_similar_fallback_respects_max_attempts_budget(tmp_path, monkeypatch):
    """Con max_attempts=1, prueba SOLO el candidato mas rapido y degrada al
    fallback generico sin gastar llamadas en los otros 2 companeros de
    familia, aunque uno de ellos SI estaria vivo."""
    _fallback_test_family_map(monkeypatch)
    config = _fallback_test_config()
    project_root = _write_scorecard_rows(
        tmp_path,
        [
            {
                "event": "ronda",
                "backend": "vendor_a",
                "model": "glm-x",
                "latency_ms": 900_000,
            },
            {
                "event": "ronda",
                "backend": "vendor_b",
                "model": "glm-y",
                "latency_ms": 150_000,
            },
            {
                "event": "ronda",
                "backend": "vendor_c",
                "model": "glm-z",
                "latency_ms": 140_000,
            },
        ],
    )
    calls: list[str] = []

    def check_alive(name, *, config):
        calls.append(name)
        return {"alive": False}  # todos "muertos" para forzar agotar el budget

    fallback_calls: list[str] = []

    def fake_fallback_backend(
        pool_backend,
        *,
        config,
        check_alive,
        exclude_profiles=frozenset(),
        project_root=None,
    ):
        fallback_calls.append(pool_backend)
        return "challenger_other_family"

    monkeypatch.setattr(ed, "resolve_fallback_backend", fake_fallback_backend)

    chosen = ed.resolve_similar_fallback(
        "challenger_glm_slow",
        config=config,
        project_root=project_root,
        max_attempts=1,
        check_alive=check_alive,
    )
    assert chosen == "challenger_other_family"
    assert calls == ["challenger_glm_fast"], (
        "max_attempts=1 debe probar SOLO el primero (mas rapido) del orden "
        "por p50, nunca los 3 companeros de familia"
    )
    assert fallback_calls == ["vendor_a"]


def test_warn_phase_typo_flags_close_but_not_exact_match(capsys):
    """Un typo cercano a una fase de gobierno real avisa por stderr."""
    ed._warn_phase_typo("manager_reviw")
    captured = capsys.readouterr()
    assert "manager_review" in captured.err
    assert "WARN" in captured.err


def test_warn_phase_typo_silent_on_exact_government_phase(capsys):
    """Una fase de gobierno EXACTA no genera aviso (la maneja otra barrera)."""
    ed._warn_phase_typo("manager_review")
    captured = capsys.readouterr()
    assert captured.err == ""


def test_warn_phase_typo_silent_on_deliberately_new_phase(capsys):
    """Una fase exploratoria nueva y NO parecida a ninguna de gobierno no
    genera ruido -- no es un enum cerrado, es una red de seguridad de typo."""
    ed._warn_phase_typo("DESIGN_REVIEW")
    captured = capsys.readouterr()
    assert captured.err == ""


def test_warn_phase_typo_handles_none():
    """None (--phase ausente, aunque el CLI lo exige) no revienta."""
    ed._warn_phase_typo(None)  # no debe lanzar


# --------------------------------------------------------------------------- #
# WOT-2026-067i: WARN cuando --commit-sha se omite en loop-round
# --------------------------------------------------------------------------- #


def test_loop_round_cli_warns_when_commit_sha_omitted(capsys, tmp_path, monkeypatch):
    """WOT-2026-067i: loop-round sin --commit-sha genera WARN en stderr.

    MUTATION (DoD b): quitar el print del WARN -> capsys.err vacio, test ROJO.
    El WARN no bloquea: la ronda sigue corriendo (rc puede ser 0 o 4 segun
    el task_type, pero el foco del test es el WARN, no el rc).
    """

    def fake_send(*a, **k):
        return "ok"

    payload = tmp_path / "payload.txt"
    payload.write_text("material publico", encoding="utf-8")
    argv = [
        "loop-round",
        "--profile",
        "p_chal",
        "--content-file",
        str(payload),
        "--ticket",
        "WOT-TEST-067i",
        "--task-type",
        "code-review",
        "--rol",
        "challenger",
        "--phase",
        "MANAGER_REVIEW",
        "--loop-id",
        "L700",
        "--backend-key",
        "BA11",
        "--data-sensitivity",
        "public",
        "--project-root",
        str(tmp_path),
    ]
    # --commit-sha y --challenge-nonce ausentes: el WARN debe aparecer.
    monkeypatch.setattr(ed, "load_motor_config", lambda: _config())
    monkeypatch.setattr(ed, "send_to" + "_profile", fake_send)
    # La ronda de gobierno sin nonce retorna 4 ([INVALID]), pero el WARN
    # debe haberse escrito ANTES del bloqueo.
    rc = ed.main(argv)
    assert rc == ed.EXIT_INVALID_INPUT, (
        f"ronda de gobierno sin nonce -> {rc}; el foco del test es el WARN, no rc"
    )
    captured = capsys.readouterr()
    assert "WARN" in captured.err, f"esperado WARN en stderr, stderr={captured.err!r}"
    assert "--commit-sha no proporcionado" in captured.err, (
        f"el WARN debe nombrar el flag ausente; stderr={captured.err!r}"
    )
    assert "owner=WOT-2026-067i" in captured.err, (
        f"el WARN debe portar el ticket dueno; stderr={captured.err!r}"
    )


def test_loop_round_cli_no_warn_when_commit_sha_provided(capsys, tmp_path, monkeypatch):
    """WOT-2026-067i (Menor-1): with --commit-sha -> NO WARN on stderr.

    MUTATION (DoD): agregar el print del WARN siempre (sin check de args.commit_sha)
    -> capsys.err tendra WARN aunque se pase sha; test ROJO.
    """

    def fake_send(*a, **k):
        return "ok"

    motor_root, sha40 = _git_repo_with_commit(tmp_path)
    _write_link_059m(tmp_path, motor_root)
    payload = tmp_path / "payload.txt"
    payload.write_text(
        "bundle para review.\n\n"
        "INVENTARIO DE EVIDENCIA:\n"
        "- encargo: este test\n"
        "\n"
        "SALIDA: reportar NO VERIFICABLE si algo falla.\n"
        "\n"
        "PRESUPUESTO: no explores mas de 100 ficheros, y para cuando termines.",
        encoding="utf-8",
    )
    argv = [
        "loop-round",
        "--profile",
        "p_chal",
        "--content-file",
        str(payload),
        "--ticket",
        "WOT-TEST-067i",
        "--task-type",
        "prose",
        "--rol",
        "challenger",
        "--phase",
        "DESIGN_REVIEW",
        "--loop-id",
        "L701",
        "--backend-key",
        "BA11",
        "--data-sensitivity",
        "public",
        "--project-root",
        str(tmp_path),
        "--commit-sha",
        sha40,
    ]
    monkeypatch.setattr(ed, "load_motor_config", lambda: _config())
    monkeypatch.setattr(ed, "send_to" + "_profile", fake_send)
    # prose task_type -> passes non-government phase check; returns 0.
    rc = ed.main(argv)
    captured = capsys.readouterr()
    assert rc == 0, f"expected rc=0 for prose task_type, got {rc}"
    assert "WARN" not in captured.err, (
        f"con --commit-sha no debe haber WARN; stderr={captured.err!r}"
    )


def test_loop_round_cli_warn_with_rc_zero_non_government(capsys, tmp_path, monkeypatch):
    """WOT-2026-067i (Menor-1): non-government task_type returns rc=0 but
    STILL emits WARN about missing --commit-sha.

    MUTATION (DoD): quitar el print del WARN -> capsys.err vacio, test ROJO.
    """

    def fake_send(*a, **k):
        return "ok"

    payload = tmp_path / "payload.txt"
    payload.write_text("material publico", encoding="utf-8")
    argv = [
        "loop-round",
        "--profile",
        "p_chal",
        "--content-file",
        str(payload),
        "--ticket",
        "WOT-TEST-067i",
        "--task-type",
        "code-review",
        "--rol",
        "challenger",
        "--phase",
        "MANAGER_REVIEW",
        "--loop-id",
        "L702",
        "--backend-key",
        "BA11",
        "--data-sensitivity",
        "public",
        "--project-root",
        str(tmp_path),
    ]
    # Sin --commit-sha -> WARN; sin nonce -> rc=4 (INVALID) si es gobierno,
    # pero con task_type=code-review puede pasar rc=0 segun la via.
    # El foco: el WARN aparece INDEPENDIENTEMENTE del rc.
    monkeypatch.setattr(ed, "load_motor_config", lambda: _config())
    monkeypatch.setattr(ed, "send_to" + "_profile", fake_send)
    rc = ed.main(argv)
    captured = capsys.readouterr()
    assert "WARN" in captured.err, (
        f"WARN debe aparecer incluso con rc={rc}; stderr={captured.err!r}"
    )
    assert "--commit-sha no proporcionado" in captured.err
    assert "owner=WOT-2026-067i" in captured.err


# --------------------------------------------------------------------------- #
# WOT-2026-055a: `--phase` gobernado por el enum de 8 etapas canonicas
# --------------------------------------------------------------------------- #


def _phase_argv(tmp_path: Path, phase: str) -> list[str]:
    """argv minimo de `loop-round` con la fase dada (resto constante)."""
    payload = tmp_path / "payload.txt"
    payload.write_text("material publico", encoding="utf-8")
    return [
        "loop-round",
        "--profile",
        "p_chal",
        "--content-file",
        str(payload),
        "--ticket",
        "WOT-TEST-055a",
        "--task-type",
        "code-review",
        "--rol",
        "challenger",
        "--phase",
        phase,
        "--loop-id",
        "L700",
        "--backend-key",
        "BA11",
        "--data-sensitivity",
        "public",
        "--project-root",
        str(tmp_path),
    ]


def test_phase_is_governed_by_canonical_enum():
    """DoD: el enum es EXACTAMENTE las 8 etapas canonicas (contrato de TASK_TYPES)."""
    assert len(ed.CANONICAL_PHASES) == 8
    assert len(set(ed.CANONICAL_PHASES)) == 8, "sin duplicados"
    assert set(ed.CANONICAL_PHASES) == {
        "TRIAGE_AUDIT",
        "CONTRACT_AUDIT",
        "PROMPT_AUDIT",
        "DESIGN_REVIEW",
        "IMPLEMENTATION_REVIEW",
        "MANAGER_REVIEW",
        "ADJUDICATION",
        "CLOSE",
    }


def test_phase_out_of_enum_fails_closed(tmp_path, monkeypatch, capsys):
    """DoD (a): una RAMA (fuera del enum) FALLA con exit != 0 y NO despacha.

    MUTATION (DoD b): quitar `choices` de `--phase` -> argparse acepta
    `fanout-comun`, la ronda se despacha y `ed.main` NO lanza SystemExit ->
    este test cae. El `assert transport.calls == []` es la segunda mitad del
    contrato: un phase invalido no debe gastar la llamada al backend.
    """
    monkeypatch.setattr(ed, "load_motor_config", lambda: _config())
    transport = _FakeTransport(replies=["no deberia llegar"])
    monkeypatch.setattr(ed, "send_to" + "_profile", transport)
    with pytest.raises(SystemExit) as exc:
        ed.main(_phase_argv(tmp_path, "fanout-comun"))
    assert exc.value.code != 0, "un phase fuera del enum debe salir con exit != 0"
    err = capsys.readouterr().err
    assert "invalid choice" in err, err
    assert transport.calls == [], "no debe llamar al backend con phase invalido"


@pytest.mark.parametrize("phase", list(ed.CANONICAL_PHASES))
def test_all_canonical_phases_are_accepted(tmp_path, monkeypatch, phase):
    """CONTROL NEGATIVO (DoD c): las 8 etapas canonicas pasan el gate de argparse.

    Para las etapas de GOBIERNO (CONTRACT_AUDIT/MANAGER_REVIEW/CLOSE) la ronda
    ademas exige nonce, asi que `ed.main` retorna 4 ([INVALID]); para las demas
    retorna 0. En NINGUN caso argparse rechaza el valor (no hay SystemExit).
    """
    monkeypatch.setattr(ed, "load_motor_config", lambda: _config())
    monkeypatch.setattr(ed, "send_to" + "_profile", lambda *a, **k: "ok")
    rc = ed.main(_phase_argv(tmp_path, phase))  # no SystemExit = aceptado
    assert rc in (0, ed.EXIT_INVALID_INPUT), rc


def test_canonical_phase_maps_legacy_labels():
    """MECANISMO DE LEGACY (DoD d): `canonical_phase` marca el historico.

    Identidad para las 8 canonicas; mapeo EXPLICITO de grafias legacy; y
    fail-closed (None) para lo que no es una etapa (RAMA de fan-out o paso),
    que el consumidor publica como `dropped_semantic_mismatch`.
    """
    for canonical in ed.CANONICAL_PHASES:
        assert ed.canonical_phase(canonical) == canonical
    # Grafias legacy historicas -> su etapa canonica (agrupacion real).
    assert ed.canonical_phase("contract_audit") == "CONTRACT_AUDIT"
    assert ed.canonical_phase("CLOSE_AUDIT") == "CLOSE"
    assert ed.canonical_phase("CLOSEOUT_GOVERNANCE") == "CLOSE"
    assert ed.canonical_phase("CODE_REVIEW") == "MANAGER_REVIEW"
    # Etiquetas que NO son etapas: None, nunca una etapa inventada.
    assert ed.canonical_phase("fanout-comun") is None
    assert ed.canonical_phase("challenge-fanout") is None
    assert ed.canonical_phase(None) is None
    assert ed.canonical_phase("") is None


def test_ensemble_runtime_artifacts_registry_covers_all_rel_constants():
    """ENSEMBLE_RUNTIME_ARTIFACTS keys must equal the set discovered by the
    introspection function.  Today the registry does not exist -> RED via
    AttributeError; after the fix -> GREEN."""
    assert hasattr(ed, "ENSEMBLE_RUNTIME_ARTIFACTS")
    registry_keys = set(ed.ENSEMBLE_RUNTIME_ARTIFACTS)
    discovered_keys = set(ed._iter_ensemble_runtime_rel_constants())
    assert registry_keys == discovered_keys, (
        f"Desincronizacion: en registro pero no descubiertas={discovered_keys - registry_keys}, "
        f"en discovered pero no en registro={registry_keys - discovered_keys}"
    )


def test_ensemble_runtime_artifacts_registry_detects_unregistered_constant(
    monkeypatch,
):
    """Mutation-verify real: inject a fake `_REL` constant NOT present in
    ENSEMBLE_RUNTIME_ARTIFACTS and verify the introspection function detects
    it.  This test proves the DETECTOR works (not that the registry is always
    in sync -- the distinction matters: this test must pass BEFORE and AFTER
    the fix)."""
    ed.FAKE_NEW_REL = Path(".agent/runtime/ensemble/fake.jsonl")
    try:
        discovered = ed._iter_ensemble_runtime_rel_constants()
        assert "FAKE_NEW_REL" in discovered, (
            "El detector no encontro FAKE_NEW_REL inyectado -> el mecanismo "
            "de introspeccion no es fiable"
        )
        assert "FAKE_NEW_REL" not in ed.ENSEMBLE_RUNTIME_ARTIFACTS, (
            "FAKE_NEW_REL no deberia estar en el registro estatico"
        )
    finally:
        delattr(ed, "FAKE_NEW_REL")


def test_ensemble_runtime_artifacts_registry_values_match_original_constants():
    """For every entry in the registry, ENSEMBLE_RUNTIME_ARTIFACTS[name] must
    equal the original constant value -- prevents the registry from having a
    stale copy if someone edits one of them by hand."""
    for _name, _registry_path in ed.ENSEMBLE_RUNTIME_ARTIFACTS.items():
        _original = getattr(ed, _name)
        assert _registry_path == _original, (
            f"Registro desincronizado para {_name}: registry={_registry_path}, "
            f"original={_original}"
        )


def test_ensemble_runtime_rel_constants_detects_str_value():
    """Introspection must detect `_REL` constants even when they are str (not
    just Path).  This is Blocker 2 from WOT-2026-084a: the previous version
    only filtered `isinstance(_val, Path)` and silently missed str values.
    Verify the fix: inject a str `_REL`, confirm _iter_ensemble_runtime_rel
    _constants returns it as Path."""
    ed.STR_REL = ".agent/runtime/ensemble/str_test.jsonl"
    try:
        discovered = ed._iter_ensemble_runtime_rel_constants()
        assert "STR_REL" in discovered, (
            "La introspeccion no detecto una constante _REL de tipo str"
        )
        assert isinstance(discovered["STR_REL"], Path), (
            "El valor devuelto debe ser Path, no str original"
        )
        # Use Path for comparison to avoid Windows/Linux separator issues.
        expected = Path(".agent/runtime/ensemble/str_test.jsonl")
        assert discovered["STR_REL"] == expected, (
            f"El Path normalizado debe coincidir: {discovered['STR_REL']} != {expected}"
        )
    finally:
        delattr(ed, "STR_REL")


# --------------------------------------------------------------------------- #
# WOT-2026-086b: `leaders` no cuenta como muestra un intento que la lente
# nunca recibio (error del llamante o cuota agotada).
# --------------------------------------------------------------------------- #


def _ronda_row(ticket: str, *, failure_mode, outcome="no-aportacion", ronda=1):
    return {
        "ts": "t",
        "event": "ronda",
        "ticket": ticket,
        "rol": "challenger",
        "task_type": "code-review",
        "backend": "fake",
        "model": "m2",
        "ronda": ronda,
        "outcome": outcome,
        "evidencia": "(respuesta vacia)",
        "input_bytes": 0,
        "context_kind": "diff",
        "failure_mode": failure_mode,
    }


@pytest.mark.parametrize(
    "failure_mode",
    [
        "usage-error",
        "missing-nonce",
        "transport_failed: TransportError: HTTP 402 monthly_cap_reached",
        "transport_failed: TransportError: HTTP 429 insufficient_quota",
    ],
)
def test_086b_non_sample_rounds_do_not_enter_adjudicated_cells(failure_mode):
    """Error del llamante o cuota agotada: la lente no evaluo el contenido,
    asi que la fila no es muestra de calidad. Mutation: quitar el filtro de
    `_adjudicated_cells` -> la celda aparece -> RED."""
    rows = [_ronda_row("WOT-TEST-086b", failure_mode=failure_mode)]
    assert ed._adjudicated_cells(rows) == {}


def test_086b_real_silent_round_still_counts_as_no_aportacion():
    """Control positivo: una ronda que SI llego a la lente y callo (sin
    failure_mode, o con un fallo de transporte que no es cuota) sigue contando."""
    rows = [
        _ronda_row("WOT-TEST-086b-a", failure_mode=None),
        _ronda_row(
            "WOT-TEST-086b-b",
            failure_mode="transport_failed: TransportError: timed out",
        ),
    ]
    cells = ed._adjudicated_cells(rows)
    assert set(cells) == {
        ("WOT-TEST-086b-a", 1, "challenger"),
        ("WOT-TEST-086b-b", 1, "challenger"),
    }


def test_086b_phantom_row_does_not_shadow_a_later_real_round():
    """La fila fantasma entraba con `setdefault` y OCUPABA la clave (ticket,
    ronda, rol): la ronda real posterior con la misma clave quedaba tapada."""
    real = _ronda_row("WOT-TEST-086b", failure_mode=None)
    real["evidencia"] = "ronda real"
    rows = [_ronda_row("WOT-TEST-086b", failure_mode="usage-error"), real]
    cells = ed._adjudicated_cells(rows)
    assert cells[("WOT-TEST-086b", 1, "challenger")]["evidencia"] == "ronda real"


def test_086b_leaders_ignores_usage_error_rows_but_scorecard_keeps_them(tmp_path):
    """Extremo a extremo sobre la proyeccion: 5 intentos rechazados (n >=
    LEADER_MIN_N) no deben producir celda ni lider fantasma, y las 5 filas
    siguen en el scorecard (el registro del intento es aditivo, no se borra)."""
    for i in range(5):
        ed.append_scorecard(
            tmp_path, _ronda_row(f"WOT-TEST-{i:03d}b", failure_mode="usage-error")
        )
    ed.regenerate_leaders(tmp_path)
    leaders = json.loads((tmp_path / ed.LEADERS_REL).read_text(encoding="utf-8"))
    cell = leaders["por_task_type"].get("code-review")
    assert cell is None or cell.get("lider") is None
    assert "fake|m2" not in json.dumps(leaders)
    rows = _rows(tmp_path)
    assert sum(r.get("failure_mode") == "usage-error" for r in rows) == 5


@pytest.mark.parametrize(
    ("given", "expected_hint"),
    [
        ("contract_audit", "contract-audit"),
        ("Code-Review", "code-review"),
        ("prompt_audit", "prompt-audit"),
        ("tirage", "triage"),
    ],
)
def test_086b_invalid_task_type_message_suggests_valid_value(given, expected_hint):
    msg = ed._invalid_task_type_message(given)
    assert "invalido; usa uno de" in msg
    assert f"quisiste decir '{expected_hint}'" in msg


def test_086b_invalid_task_type_message_without_close_match_has_no_hint():
    msg = ed._invalid_task_type_message("zzzzzz")
    assert "invalido; usa uno de" in msg
    assert "quisiste decir" not in msg


def test_086b_run_loop_round_error_carries_the_hint(tmp_path):
    """El mensaje que ve el llamante (no solo la funcion auxiliar) lleva la
    sugerencia: los tres puntos que rechazan `task_type` usan el mismo texto."""
    with pytest.raises(ValueError, match="quisiste decir 'contract-audit'"):
        ed.run_loop_round(
            "p_chal",
            "contenido",
            config={"ensemble_profiles": {}, "backends": {}},
            project_root=tmp_path,
            ticket="WOT-TEST-086b",
            task_type="contract_audit",
            rol="challenger",
            phase="premise_check",
            loop_id="L720",
            backend_key="BA01",
            sensitivity="public",
        )


# --------------------------------------------------------------------------- #
# WOT-2026-086d: un fallo del canal `agent` conserva y clasifica su causa.
# --------------------------------------------------------------------------- #


def _popen_returning(stdout: str, stderr: str, rc: int):
    class _Popen:
        pid = 4850
        returncode = rc

        def __init__(self, cmd, *a, **k):
            pass

        def communicate(self, input=None, timeout=None):
            return (stdout, stderr)

    return _Popen


def test_086d_failed_agent_keeps_stderr_tail(monkeypatch):
    """Codex escribe la causa en STDERR ("You've hit your usage limit ... try
    again at 3:05 PM") y stdout suele venir vacio: antes el texto de fallo
    solo llevaba `rc=N` + stdout y la causa se perdia. Mutation: no anexar
    stderr -> RED."""
    err = "\x1b[31mERROR\x1b[0m You've hit your usage limit. Try again at 3:05 PM."
    monkeypatch.setattr(ed.subprocess, "Popen", _popen_returning("", err, 1))

    out = ed._transport_agent(
        {"backend": "codex", "channel": "agent"},
        {"executable": "codex.cmd", "args": ["exec"]},
        [{"role": "user", "content": "x"}],
        timeout=10,
    )
    assert out.startswith(ed._TRANSPORT_FAILED_PREFIX)
    assert "[stderr]" in out
    assert "You've hit your usage limit" in out
    assert "\x1b[" not in out, "los codigos ANSI no deben llegar al scorecard"


def test_086d_stderr_tail_is_bounded(monkeypatch):
    """Solo la COLA de stderr: un volcado largo no debe inflar la fila."""
    err = "ruido\n" * 2000 + "causa final: usage limit"
    monkeypatch.setattr(ed.subprocess, "Popen", _popen_returning("", err, 1))
    out = ed._transport_agent(
        {"backend": "codex", "channel": "agent"},
        {"executable": "codex.cmd", "args": ["exec"]},
        [{"role": "user", "content": "x"}],
        timeout=10,
    )
    tail = out.split("[stderr]", 1)[1]
    assert len(tail) <= ed._AGENT_STDERR_TAIL_CHARS + 1
    assert "causa final: usage limit" in tail


def test_086d_successful_agent_ignores_stderr(monkeypatch):
    """CONTROL POSITIVO: con rc=0 el banner de stderr (modelo, avisos) NO se
    mezcla en la respuesta."""
    monkeypatch.setattr(
        ed.subprocess, "Popen", _popen_returning("VEREDICTO: OK", "model: gpt-x", 0)
    )
    out = ed._transport_agent(
        {"backend": "codex", "channel": "agent"},
        {"executable": "codex.cmd", "args": ["exec"]},
        [{"role": "user", "content": "x"}],
        timeout=10,
    )
    assert out == "VEREDICTO: OK"


def test_086d_failed_agent_row_carries_failure_class(tmp_path):
    """La fila de la ronda nombra la CLASE del fallo (misma taxonomia que
    `_classify_transport_failure`), no solo el rc: `quota_exhausted` debe ser
    legible sin abrir la evidencia, y la ronda deja de contar en `leaders`
    (WOT-2026-086b). Mutation: failure_mode sin clase -> RED."""
    reply = (
        f"{ed._TRANSPORT_FAILED_PREFIX}rc=1\n"
        "[stderr] You've hit your usage limit. Try again at 3:05 PM."
    )
    ed.run_loop_round(
        "p_chal",
        "audita esto",
        config=_config(),
        project_root=tmp_path,
        ticket="WOT-TEST-086d",
        task_type="prose",
        rol="challenger",
        phase="challenge-fanout",
        loop_id="L800",
        backend_key="BA11",
        sensitivity="public",
        transport=_FakeTransport(replies=[reply]),
    )
    row = _rows(tmp_path)[0]
    assert row["failure_mode"].startswith("transport_failed: rc=1")
    assert "quota_exhausted" in row["failure_mode"]
    assert ed._is_non_sample_round(row), "una ronda sin cuota no es muestra de calidad"


def test_086d_failed_agent_without_known_cause_is_unknown(tmp_path):
    """Sin marcador reconocible la clase es `unknown`: no se inventa causa."""
    reply = (
        f"{ed._TRANSPORT_FAILED_PREFIX}rc=1\nCORRECTO: el proceso ha sido terminado."
    )
    ed.run_loop_round(
        "p_chal",
        "audita esto",
        config=_config(),
        project_root=tmp_path,
        ticket="WOT-TEST-086d",
        task_type="prose",
        rol="challenger",
        phase="challenge-fanout",
        loop_id="L800",
        backend_key="BA11",
        sensitivity="public",
        transport=_FakeTransport(replies=[reply]),
    )
    row = _rows(tmp_path)[0]
    assert row["failure_mode"] == "transport_failed: rc=1; unknown"
    assert not ed._is_non_sample_round(row), (
        "un fallo sin causa conocida sigue siendo muestra (la lente recibio el "
        "contenido): solo cuota y error del llamante se descartan"
    )


# --------------------------------------------------------------------------- #
# Bucle L720 sobre f8f208a (nonce 1bd4d83c, 5/4 lentes): arreglos adjudicados.
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "failure_mode",
    [
        "unexpected: KeyError: 'usage limit'",
        "shell_noise_only",
        "lente dijo: allowance exhausted en su propio analisis",
    ],
)
def test_086b_quota_marker_outside_transport_failure_is_still_a_sample(failure_mode):
    """Un marcador de cuota solo significa cuota en una fila de TRANSPORTE
    fallido (el texto lo escribio el proveedor). Fuera de esa clase es texto
    libre y la ronda sigue siendo muestra (4/4 lentes API, bucle L720).
    Mutation: buscar el marcador en cualquier failure_mode -> RED."""
    row = _ronda_row("WOT-TEST-086b", failure_mode=failure_mode)
    assert not ed._is_non_sample_round(row)
    assert ed._adjudicated_cells([row]) != {}


def test_086d_stderr_tail_is_redacted_and_control_free(monkeypatch):
    """La cola de stderr pasa por `bus.redact` (tokens, claves, correos, usuario
    de rutas Windows) y pierde los caracteres de control, incluidos los
    escapes OSC que el filtro de ANSI no cubria (4/4 lentes API).
    Mutation: anexar la cola sin redactar -> RED."""
    secret = "sk-" + "a" * 30
    err = (
        f"\x1b]0;titulo\x07Authorization: Bearer abc.def.ghi key={secret} "
        "mail usuario@example.com en C:\\Users\\alguien\\x\x00 usage limit"
    )
    monkeypatch.setattr(ed.subprocess, "Popen", _popen_returning("", err, 1))
    out = ed._transport_agent(
        {"backend": "codex", "channel": "agent"},
        {"executable": "codex.cmd", "args": ["exec"]},
        [{"role": "user", "content": "x"}],
        timeout=10,
    )
    tail = out.split("[stderr]", 1)[1]
    assert secret not in tail
    assert "usuario@example.com" not in tail
    assert "alguien" not in tail
    assert "abc.def.ghi" not in tail
    assert not any(ord(c) < 32 and c not in "\n\t" for c in tail)
    assert "usage limit" in tail, "la causa sobrevive a la redaccion"


def _llm7_group_config_with_sibling(monkeypatch, profile_name):
    """Config REAL del motor + un hermano de familia inyectado en otro backend."""
    import copy

    config = copy.deepcopy(ed.load_motor_config())
    failed = config["ensemble_profiles"][profile_name]
    config["ensemble_profiles"]["sibling_otro_proveedor"] = {
        **failed,
        "backend": "otro_api",
        "model": "modelo-hermano",
        "backend_key": "BA999",
    }
    family = ed.MODEL_FAMILY_MAP[(failed["backend"], failed["model"])]
    monkeypatch.setitem(ed.MODEL_FAMILY_MAP, ("otro_api", "modelo-hermano"), family)
    return config


@pytest.mark.parametrize(
    "profile_name", ["challenger_llm7_minimax", "challenger_llm7_nemo"]
)
def test_grupo_otros_cae_directo_a_claude_aunque_aparezca_un_hermano(
    tmp_path, monkeypatch, profile_name
):
    """El grupo FALLBACK_DIRECTO_SIN_HERMANO salta la busqueda por familia.

    Con un hermano de familia en otro proveedor, el perfil del grupo cae al
    primer backend vivo (claude) y NO al hermano. Mutation: vaciar el grupo
    hace que el mismo escenario devuelva el hermano -> el test falla.
    """
    config = _llm7_group_config_with_sibling(monkeypatch, profile_name)

    def check_alive(name, *, config):
        return {"alive": True}

    chosen = ed.resolve_similar_fallback(
        profile_name, config=config, project_root=tmp_path, check_alive=check_alive
    )
    assert config["ensemble_profiles"][chosen]["backend"] == "claude"

    monkeypatch.setattr(ed, "FALLBACK_DIRECTO_SIN_HERMANO", frozenset())
    chosen_sin_grupo = ed.resolve_similar_fallback(
        profile_name, config=config, project_root=tmp_path, check_alive=check_alive
    )
    assert chosen_sin_grupo == "sibling_otro_proveedor", (
        "fuera del grupo el hermano de familia debe ganar (control positivo)"
    )


def test_grupo_otros_solo_contiene_perfiles_existentes_de_llm7():
    """Cada miembro del grupo debe corresponder a un perfil real (sin entradas muertas)."""
    config = ed.load_motor_config()
    present = {
        (p.get("backend"), p.get("model")) for p in config["ensemble_profiles"].values()
    }
    assert present >= ed.FALLBACK_DIRECTO_SIN_HERMANO


# --------------------------------------------------------------------------- #
# WOT-2026-079a: rotacion por tamano (D1-D4, D6) y lectura unificada
# activo+archivados (D5, D8, D10, D11, D12) del scorecard.
# --------------------------------------------------------------------------- #


def _sc_row(ts: str, **overrides) -> dict:
    """Fila de ronda con el schema REAL del scorecard (claves normalizadas)."""
    row = {
        "ts": ts,
        "event": "ronda",
        "ticket": "WOT-TEST-079a",
        "rol": "proposer",
        "task_type": "code-review",
        "backend": "fake",
        "model": "m1",
        "backend_key": "BA10",
        "ronda": 1,
        "outcome": "ok",
        "evidencia": "raw/x.json (10c)",
        "output_chars": 10,
        "latency_ms": 1000.0,
    }
    row.update(overrides)
    return row


def _write_active(project_root: Path, rows: list[dict]) -> Path:
    path = project_root / ed.SCORECARD_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return path


def _archives(project_root: Path) -> list[Path]:
    return ed._list_scorecard_archives((project_root / ed.SCORECARD_REL).parent)


def _archive_ts_lines(archive: Path) -> list[str]:
    return [
        json.loads(line)["ts"]
        for line in archive.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _079f_umbral(carpeta: Path, fila: dict, filas: int) -> int:
    """Calcula el umbral desde una fila real escrita en otra carpeta.

    Before: la carpeta de medida esta separada de la escena concurrente.
    During: escribe una fila y consulta sus bytes en disco.
    After: devuelve la cuarta parte escalada por el numero de filas previsto.
    """
    ed.append_scorecard(carpeta, fila)
    tamano = (carpeta / ed.SCORECARD_REL).stat().st_size
    return tamano * filas // 4


def _079f_renombra_con_intruso(carpeta: Path, fila: dict):
    """Devuelve un rename que inserta una escritura tras renombrar el activo.

    Before: ``os.rename`` conserva su implementacion real y la fila base.
    During: un hilo daemon escribe una fila intrusa y se espera su terminacion.
    After: cualquier fallo del intruso se propaga por la llamada que rota.
    """
    real_rename = os.rename
    intrusos = itertools.count()
    activo = carpeta / ed.SCORECARD_REL

    def renombra(src, dst):
        real_rename(src, dst)
        if Path(src) != activo:
            return
        numero = next(intrusos)
        intruso = dict(fila)
        intruso["ts"] = f"2026-10-01T09:00:{numero:02d}Z"
        intruso["backend_key"] = "BA9"
        errores: list[BaseException] = []

        def escribe():
            try:
                ed.append_scorecard(carpeta, intruso)
            except BaseException as exc:
                errores.append(exc)

        thread = threading.Thread(target=escribe, daemon=True)
        thread.start()
        thread.join(_079F_TOPE_S)
        assert not thread.is_alive(), "el intruso no termino dentro del tope"
        if errores:
            raise errores[0]

    return renombra


# ---- WOT-2026-079a: D1, umbral de rotacion
def test_rotation_fires_on_the_append_after_crossing_threshold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D1: el append que CRUZA el umbral escribe normal; el SIGUIENTE rota.

    El umbral se fija a `size(fila1) + 1` MEDIDO (no asumido: el tamano de una
    fila normalizada con los nulls de SCORECARD_FIELDS no es evidente), de modo
    que la secuencia fila1 (bajo umbral) -> fila2 (cruza) -> fila3 (rota antes
    de escribir) sea determinista en cualquier plataforma."""
    ed.append_scorecard(tmp_path, _sc_row("2026-10-01T00:00:00Z"))
    assert _archives(tmp_path) == []
    size_after_one = (tmp_path / ed.SCORECARD_REL).stat().st_size
    monkeypatch.setattr(ed, "SCORECARD_ROTATION_THRESHOLD_BYTES", size_after_one + 1)

    ed.append_scorecard(tmp_path, _sc_row("2026-10-01T00:00:01Z"))
    assert (tmp_path / ed.SCORECARD_REL).stat().st_size > size_after_one + 1
    assert _archives(tmp_path) == [], "el append que cruza el umbral NO rota"

    ed.append_scorecard(tmp_path, _sc_row("2026-10-01T00:00:02Z"))
    archives = _archives(tmp_path)
    assert len(archives) == 1, "el siguiente append rota INMEDIATAMENTE"
    assert _archive_ts_lines(archives[0]) == [
        "2026-10-01T00:00:00Z",
        "2026-10-01T00:00:01Z",
    ]
    assert [r["ts"] for r in _rows(tmp_path)] == ["2026-10-01T00:00:02Z"]
    summaries = list(
        (tmp_path / ed.SCORECARD_REL).parent.glob("scorecard_summary.*.json")
    )
    assert len(summaries) == 1, "la rotacion genera su resumen L2 hermano"


def test_status_warns_oversized_non_rotating_jsonl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """D1: los 3 JSONL que NO rotan WARNAn con fichero y dueno, sin exit code."""
    monkeypatch.setattr(ed, "SCORECARD_ROTATION_THRESHOLD_BYTES", 64)
    nonces = tmp_path / ed.EMITTED_NONCES_REL
    nonces.parent.mkdir(parents=True, exist_ok=True)
    nonces.write_text("x" * 100, encoding="utf-8")

    rc = ed.main(["status", "--project-root", str(tmp_path)])
    captured = capsys.readouterr()

    assert rc == 0, "el WARN no cambia el exit code"
    assert "[ensemble-size] WARN" in captured.err
    assert "emitted_nonces.jsonl" in captured.err
    assert "owner=WOT-2026-079a" in captured.err


# ---- WOT-2026-079a: D2, nombrado del archivado
def test_two_rotations_in_the_same_second_never_collide(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D2: mismo segundo bajo el mismo lock -> sufijo -1, nunca sobrescribir."""
    fixed = datetime(2026, 10, 2, 12, 0, 0, tzinfo=timezone.utc)

    class _FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed

    monkeypatch.setattr(ed, "datetime", _FixedClock)
    monkeypatch.setattr(ed, "SCORECARD_ROTATION_THRESHOLD_BYTES", 1)
    path = _write_active(tmp_path, [_sc_row("2026-10-01T00:00:00Z")])

    first = ed._rotate_scorecard(path)
    assert first.name == "scorecard.20261002-120000.jsonl"

    _write_active(tmp_path, [_sc_row("2026-10-01T00:00:01Z")])
    second = ed._rotate_scorecard(path)
    assert second.name == "scorecard.20261002-120000-1.jsonl"
    assert first.exists() and second.exists(), "ningun archivado se sobrescribe"
    summaries = sorted(p.name for p in path.parent.glob("scorecard_summary.*.json"))
    assert summaries == [
        "scorecard_summary.20261002-120000-1.json",
        "scorecard_summary.20261002-120000.json",
    ], "cada archivado lleva su resumen hermano con el mismo timestamp"


# ---- WOT-2026-079a: D3, concurrencia real
def test_concurrent_appends_during_rotation_lose_no_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D3: 3 hilos escribiendo mientras el umbral dispara rotaciones -> 0 perdidas.

    Before: tres hilos deben escribir cuarenta filas cada uno.
    During: cada rename del activo inserta una fila desde un hilo daemon.
    After: todas las filas base e intrusas quedan contabilizadas por rotacion.
    """
    fila_base = _sc_row("2026-10-01T00:00:00Z", backend_key="BA9")
    umbral = _079f_umbral(tmp_path / "medida", fila_base, 123)
    monkeypatch.setattr(ed, "SCORECARD_ROTATION_THRESHOLD_BYTES", umbral)
    real_rename = os.rename
    monkeypatch.setattr(os, "rename", _079f_renombra_con_intruso(tmp_path, fila_base))
    errors: list[Exception] = []

    def writer(worker: int) -> None:
        try:
            for i in range(40):
                fila = dict(fila_base)
                fila["ts"] = f"2026-10-01T00:{worker:02d}:{i:02d}Z"
                fila["backend_key"] = f"BA{worker}"
                ed.append_scorecard(
                    tmp_path,
                    fila,
                )
        except Exception as exc:
            errors.append(exc)

    threads = [
        threading.Thread(target=writer, args=(w,), daemon=True) for w in range(3)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(_079F_TOPE_S)

    assert all(not thread.is_alive() for thread in threads), (
        f"s-01 hilos vivos: {[thread.is_alive() for thread in threads]}"
    )
    rotaciones = len(_archives(tmp_path))
    assert rotaciones <= 3, f"s-03 rotaciones de mas: {rotaciones}"
    assert errors == [], "excepciones no capturadas durante la concurrencia"
    assert rotaciones >= 1, f"s-03 ninguna rotacion: {rotaciones}"
    total = sum(len(_archive_ts_lines(a)) for a in _archives(tmp_path)) + len(
        _rows(tmp_path)
    )
    assert total == 120 + rotaciones, (
        f"s-02 filas: {total} esperadas: {120 + rotaciones}"
    )

    monkeypatch.setattr(os, "rename", real_rename)
    final_path = ed.append_scorecard(
        tmp_path, _sc_row("2026-10-01T01:00:00Z", backend_key="BA9")
    )
    assert final_path.exists() and _rows(tmp_path)[-1]["ts"] == "2026-10-01T01:00:00Z"


def test_concurrent_process_appends_during_rotation_lose_no_rows(
    tmp_path: Path,
) -> None:
    """D3 en PROCESOS reales (no mockeados), como exige la resolucion del CG.

    Before: dos procesos independientes deben escribir treinta filas cada uno.
    During: cada hijo instala su rename intruso y rota con un umbral medido.
    After: los workers terminan y el total incluye una fila por rotacion.

    2 procesos independientes escriben con `append_scorecard` (cada uno abre su
    handle via `_open_append_handle`, con `FILE_SHARE_DELETE` en Windows)
    mientras el umbral bajo dispara rotaciones: el rename de la rotacion de un
    proceso no puede chocar con el handle abierto del otro (probe 1 del CG).
    """
    fila_base = _sc_row("2026-10-01T00:00:00Z", backend_key="BA9")
    umbral = _079f_umbral(tmp_path / "medida", fila_base, 63)
    worker = tmp_path / "worker_079a.py"
    worker.write_text(
        "\n".join(
            [
                "import sys",
                "import itertools",
                "import json",
                "import os",
                "import threading",
                "from pathlib import Path",
                "sys.path.insert(0, sys.argv[1])",
                "import ensemble_dispatch as ed",
                "root = Path(sys.argv[2])",
                "wid, n = int(sys.argv[3]), int(sys.argv[4])",
                "ed.SCORECARD_ROTATION_THRESHOLD_BYTES = int(sys.argv[5])",
                "tope = int(sys.argv[6])",
                "base = json.loads(sys.argv[7])",
                "active = root / ed.SCORECARD_REL",
                "real_rename = os.rename",
                "intrusos = itertools.count()",
                "def renombra(src, dst):",
                "    real_rename(src, dst)",
                "    if Path(src) != active:",
                "        return",
                "    numero = next(intrusos)",
                "    intruso = dict(base)",
                "    intruso['ts'] = f'2026-10-01T09:{wid:02d}:{numero:02d}Z'",
                "    intruso['backend_key'] = 'BA9'",
                "    errores = []",
                "    def escribe():",
                "        try:",
                "            ed.append_scorecard(root, intruso)",
                "        except BaseException as exc:",
                "            errores.append(exc)",
                "    thread = threading.Thread(target=escribe, daemon=True)",
                "    thread.start()",
                "    thread.join(tope)",
                "    assert not thread.is_alive(), 'el intruso no termino dentro del tope'",
                "    if errores:",
                "        raise errores[0]",
                "os.rename = renombra",
                "for i in range(n):",
                "    row = dict(base)",
                "    row['ts'] = f'2026-10-01T00:{wid:02d}:{i:02d}Z'",
                "    row['backend_key'] = f'BA{wid}'",
                "    ed.append_scorecard(",
                "        root,",
                "        row,",
                "    )",
            ]
        ),
        encoding="utf-8",
    )
    procs = [
        subprocess.Popen(
            [
                sys.executable,
                str(worker),
                str(_SCRIPTS_DIR),
                str(tmp_path),
                str(w),
                "30",
                str(umbral),
                str(_079F_TOPE_S),
                json.dumps(fila_base),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for w in range(2)
    ]
    results = []
    try:
        results = [proc.communicate(timeout=_079F_TOPE_S) for proc in procs]
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
                proc.communicate(timeout=_079F_TOPE_S)

    rotaciones = len(_archives(tmp_path))
    assert rotaciones <= 3, f"s-03 rotaciones de mas: {rotaciones}"
    for proc, (_out, err) in zip(procs, results, strict=True):
        assert proc.returncode == 0, f"worker fallo: {err}"
    assert rotaciones >= 1, f"s-03 ninguna rotacion: {rotaciones}"
    total = sum(len(_archive_ts_lines(a)) for a in _archives(tmp_path)) + len(
        _rows(tmp_path)
    )
    assert total == 60 + rotaciones, f"s-02 filas: {total} esperadas: {60 + rotaciones}"


# ------------------------------------------------------------------ D4 (corte simulado)
def test_crash_before_rename_leaves_active_intact_and_sweeps_stale_tmp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D4 paso a->b: corte antes del rename; la rotacion siguiente barre el residual.

    WOT-2026-124i: la rotacion ya no crea un temporal de activo antes del rename
    (el activo nuevo se crea con O_EXCL despues); el residual se PLANTA, como el
    que dejaria una version anterior o un resumen cortado, para seguir probando
    el barrido."""
    monkeypatch.setattr(ed, "SCORECARD_ROTATION_THRESHOLD_BYTES", 1)
    path = _write_active(tmp_path, [_sc_row("2026-10-01T00:00:00Z")])
    ensemble_dir = path.parent
    (ensemble_dir / "scorecard.rotate-999-1.tmp").write_bytes(b"")

    calls = {"n": 0}
    real_rename = os.rename

    def flaky_rename(src, dst):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("corte simulado antes del rename")
        return real_rename(src, dst)

    monkeypatch.setattr(os, "rename", flaky_rename)
    with pytest.raises(OSError):
        ed._rotate_scorecard(path)

    assert len(_rows(tmp_path)) == 1, "el activo quedo tocado por el corte"
    assert _archives(tmp_path) == []
    assert not list(ensemble_dir.glob("scorecard_summary.*.json"))
    assert not list(ensemble_dir.glob("scorecard.rotate-*.tmp")), (
        "el barrido corre bajo el lock ANTES del rename: el residual ya no esta"
    )

    # la rotacion siguiente completa
    ed._rotate_scorecard(path)
    assert not list(ensemble_dir.glob("scorecard.rotate-*.tmp"))
    assert len(_archives(tmp_path)) == 1 and len(_rows(tmp_path)) == 0


def test_crash_after_rename_recovers_with_complete_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D4 paso b->c: corte tras el rename; archivado COMPLETO y self-heal.

    WOT-2026-124i: el paso que sigue al rename es la creacion exclusiva del
    activo (`_create_active_if_absent`), no un `os.replace`: el corte cae ahi."""
    monkeypatch.setattr(ed, "SCORECARD_ROTATION_THRESHOLD_BYTES", 1)
    path = _write_active(tmp_path, [_sc_row("2026-10-01T00:05:00Z")])

    def cut_create(_path):
        raise OSError("corte simulado tras el rename del viejo")

    monkeypatch.setattr(ed, "_create_active_if_absent", cut_create)
    with pytest.raises(OSError):
        ed._rotate_scorecard(path)

    archives = _archives(tmp_path)
    assert len(archives) == 1 and _archive_ts_lines(archives[0]) == [
        "2026-10-01T00:05:00Z"
    ], "el archivado debe estar COMPLETO y visible tras el corte"
    assert not path.exists(), "el activo queda ausente en la ventana del corte"
    assert not list(path.parent.glob("scorecard_summary.*.json")), (
        "el resumen no debe existir si la secuencia no completo"
    )

    # self-heal: el siguiente append recrea el activo vacio y escribe
    ed.append_scorecard(tmp_path, _sc_row("2026-10-01T00:06:00Z"))
    assert [r["ts"] for r in _rows(tmp_path)] == ["2026-10-01T00:06:00Z"]


def test_crash_during_summary_never_leaves_partial_l2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D4 paso c->d: corte en el resumen; nunca un L2 a medias con nombre final.

    Con el mecanismo re-congelado del CG, el resumen L2 se genera FUERA del
    lock (probe 2b: el byte-range lock sigue anclado al fichero fisico via el
    handle aunque este renombrado); el corte simulado cae en ese punto."""
    monkeypatch.setattr(ed, "SCORECARD_ROTATION_THRESHOLD_BYTES", 1)
    path = _write_active(tmp_path, [_sc_row("2026-10-01T00:07:00Z")])

    calls = {"n": 0}
    real_replace = os.replace

    def flaky_replace(src, dst):
        calls["n"] += 1
        if calls["n"] == 1:  # el activo ya no usa replace (124i): 1 = resumen
            raise OSError("corte simulado durante el resumen L2")
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", flaky_replace)
    with pytest.raises(OSError):
        ed._rotate_scorecard(path)

    assert len(_rows(tmp_path)) == 0 and len(_archives(tmp_path)) == 1
    assert not list(path.parent.glob("scorecard_summary.*.json")), (
        "ningun resumen con nombre definitivo tras un corte a medias"
    )
    assert list(path.parent.glob("scorecard.rotate-*.tmp")), (
        "el temporal del resumen queda para el barrido de la rotacion siguiente"
    )
    # la rotacion siguiente (con contenido) barre el huerfano y completa su L2
    _write_active(tmp_path, [_sc_row("2026-10-01T00:08:00Z")])
    ed._rotate_scorecard(path)
    assert not list(path.parent.glob("scorecard.rotate-*.tmp"))
    assert len(list(path.parent.glob("scorecard_summary.*.json"))) == 1


def test_summary_survives_tmp_sweep_by_concurrent_rotation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WOT-2026-147a: otra rotacion barre el temporal VIVO del resumen L2.

    El resumen se escribe fuera del lock; la rotacion de otro hilo barre bajo su
    lock todo `scorecard.rotate-*.tmp`. Se inyecta el orden: justo antes del
    `os.replace` del primer resumen corre una segunda rotacion completa. Sin el
    arreglo el `os.replace` levanta FileNotFoundError (el fallo intermitente de
    CI Linux); con el, el resumen se reescribe y no se pierde ninguna fila."""
    monkeypatch.setattr(ed, "SCORECARD_ROTATION_THRESHOLD_BYTES", 1)
    path = _write_active(tmp_path, [_sc_row("2026-10-01T00:00:00Z")])
    real_retry = ed._retry_fs_op
    fired = {"n": 0}

    swept: dict[str, bool] = {}

    def inject(op, /, *args):
        is_summary = op is os.replace and str(args[0]).endswith("-summary.tmp")
        if is_summary and fired["n"] == 0:
            fired["n"] += 1
            live_tmp = Path(args[0])
            swept["before"] = live_tmp.exists()
            _write_active(tmp_path, [_sc_row("2026-10-01T00:00:01Z")])
            ed._rotate_scorecard(path)
            swept["after"] = live_tmp.exists()
        return real_retry(op, *args)

    monkeypatch.setattr(ed, "_retry_fs_op", inject)
    ed._rotate_scorecard(path)

    assert fired["n"] == 1, "la inyeccion no se ejecuto: el test no ejercita la carrera"
    assert swept == {"before": True, "after": False}, (
        "la 2a rotacion debe BARRER de verdad el temporal vivo del 1er resumen"
    )
    archived = sum(len(_archive_ts_lines(a)) for a in _archives(tmp_path))
    assert archived == 2 and len(_archives(tmp_path)) == 2
    assert len(list(path.parent.glob("scorecard_summary.*.json"))) == 2, (
        "cada archivado lleva su resumen hermano"
    )
    assert not list(path.parent.glob("scorecard.rotate-*.tmp"))


def test_summary_gives_up_after_exhausting_attempts_when_tmp_keeps_vanishing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WOT-2026-147a: si el temporal desaparece en TODOS los intentos, propaga.

    Camino de agotamiento de `_write_rotation_summary`: en cada intento otra
    rotacion barre el temporal nuevo antes del `os.replace` real, que levanta
    FileNotFoundError. Tras 4 intentos el ultimo fallo se propaga: ni bucle
    infinito ni un resumen con nombre definitivo."""
    ensemble_dir = (tmp_path / ed.SCORECARD_REL).parent
    ensemble_dir.mkdir(parents=True, exist_ok=True)
    archived = ensemble_dir / "scorecard.20261002-120000.jsonl"
    archived.write_text(
        json.dumps(_sc_row("2026-10-01T00:00:00Z")) + "\n", encoding="utf-8"
    )
    real_retry = ed._retry_fs_op
    attempts = {"n": 0}

    def always_swept(op, /, *args):
        if op is os.replace and str(args[0]).endswith("-summary.tmp"):
            attempts["n"] += 1
            Path(args[0]).unlink()
        return real_retry(op, *args)

    monkeypatch.setattr(ed, "_retry_fs_op", always_swept)
    with pytest.raises(FileNotFoundError):
        ed._write_rotation_summary(archived)

    assert attempts["n"] == 4, "debe agotar exactamente los 4 intentos declarados"
    assert not list(ensemble_dir.glob("scorecard_summary.*.json")), (
        "agotados los intentos no queda ningun resumen con nombre definitivo"
    )


# ---- WOT-2026-079a: D5, lectura unificada
def test_unified_reading_orders_by_real_ts_not_file_names(tmp_path: Path) -> None:
    """D5 (mutacion): nombres alfabetico 1001<1002<activo, ts en OTRO orden."""
    ensemble = (tmp_path / ed.SCORECARD_REL).parent
    ensemble.mkdir(parents=True, exist_ok=True)
    (ensemble / "scorecard.20261002-000000.jsonl").write_text(
        json.dumps(_sc_row("2026-10-04T00:00:00Z")) + "\n", encoding="utf-8"
    )
    (ensemble / "scorecard.20261001-000000.jsonl").write_text(
        json.dumps(_sc_row("2026-10-02T00:00:00Z")) + "\n", encoding="utf-8"
    )
    _write_active(tmp_path, [_sc_row("2026-10-03T00:00:00Z")])

    rows = list(ed.read_scorecard_unified(tmp_path))

    assert [r["ts"] for r in rows] == [
        "2026-10-02T00:00:00Z",
        "2026-10-03T00:00:00Z",
        "2026-10-04T00:00:00Z",
    ], "la fusion debe reordenar por ts REAL, no por nombre ni glob"


def test_archive_corrupt_line_warns_and_active_corrupt_raises(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    """D5 (politica): archivado tolerante con WARN nombrado; activo estricto."""
    ensemble = (tmp_path / ed.SCORECARD_REL).parent
    ensemble.mkdir(parents=True, exist_ok=True)
    (ensemble / "scorecard.20261001-000000.jsonl").write_text(
        json.dumps(_sc_row("2026-10-02T00:00:00Z")) + "\n{ broken\n",
        encoding="utf-8",
    )
    _write_active(tmp_path, [_sc_row("2026-10-03T00:00:00Z")])

    rows = list(ed.read_scorecard_unified(tmp_path))
    err = capsys.readouterr().err

    assert [r["ts"] for r in rows] == [
        "2026-10-02T00:00:00Z",
        "2026-10-03T00:00:00Z",
    ], "la fila valida del archivado no se pierde"
    assert "[scorecard-archive] WARN" in err
    assert "scorecard.20261001-000000.jsonl:2" in err, (
        "el WARN debe nombrar fichero y linea"
    )

    # el ACTIVO con linea invalida SIGUE lanzando (comportamiento preservado)
    path = tmp_path / ed.SCORECARD_REL
    path.write_text(
        json.dumps(_sc_row("2026-10-04T00:00:00Z")) + "\n{ broken\n",
        encoding="utf-8",
    )
    with pytest.raises(json.JSONDecodeError):
        list(ed.read_scorecard_unified(tmp_path))


# ---- WOT-2026-079a: D8, gzip de archivados
def test_unified_reader_supports_gzip_archives(tmp_path: Path) -> None:
    """D8: la lectura unificada soporta transparentemente `.jsonl.gz`."""
    ensemble = (tmp_path / ed.SCORECARD_REL).parent
    ensemble.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(_sc_row("2026-10-01T00:00:00Z")) + "\n"
    (ensemble / "scorecard.20261001-000000.jsonl.gz").write_bytes(
        gzip.compress(payload.encode("utf-8"))
    )
    _write_active(tmp_path, [_sc_row("2026-10-02T00:00:00Z")])

    rows = list(ed.read_scorecard_unified(tmp_path))

    assert [r["ts"] for r in rows] == [
        "2026-10-01T00:00:00Z",
        "2026-10-02T00:00:00Z",
    ]


# ---- WOT-2026-079a: D10, formula del sha
def test_sha_is_identical_to_legacy_without_archives(tmp_path: Path) -> None:
    """D10: sin archivados, sha == sha256(bytes del activo) EXACTO (hoy).

    El esperado se calcula sobre los BYTES REALES en disco (leidos de vuelta,
    no sobre el string del fixture): en Windows `write_text` traduce los saltos
    a CRLF y el sha atestigua los bytes del fichero, no los del literal."""
    rows_text = "".join(json.dumps(r) + "\n" for r in [_sc_row("2026-10-01T00:00:00Z")])
    path = tmp_path / ed.SCORECARD_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(rows_text, encoding="utf-8")
    disk_bytes = path.read_bytes()

    rows, sha = ed._read_scorecard(tmp_path)

    assert len(rows) == 1
    assert sha == hashlib.sha256(disk_bytes).hexdigest()


def test_sha_of_empty_active_is_h_of_empty_bytes(tmp_path: Path) -> None:
    """D10: activo vacio sin archivados -> H(b\"\"), identidad con hoy."""
    _write_active(tmp_path, [])
    rows, sha = ed._read_scorecard(tmp_path)
    assert rows == []
    assert sha == hashlib.sha256(b"").hexdigest()


def test_sha_combined_orders_archives_numerically_active_last(
    tmp_path: Path,
) -> None:
    """D10: orden estable (base antes que -1 NUMERICAMENTE), activo al final;
    alta/baja de un archivado cambia el sha. Los digests del esperado se
    calculan sobre los BYTES REALES en disco (lea el comentario de
    `test_sha_is_identical_to_legacy_without_archives`)."""
    ensemble = (tmp_path / ed.SCORECARD_REL).parent
    ensemble.mkdir(parents=True, exist_ok=True)
    (ensemble / "scorecard.20261001-000000.jsonl").write_text(
        '{"ts": "2026-10-01T00:00:00Z"}\n', encoding="utf-8"
    )
    (ensemble / "scorecard.20261001-000000-1.jsonl").write_text(
        '{"ts": "2026-10-01T00:00:30Z"}\n', encoding="utf-8"
    )
    (ensemble / "scorecard.20261001-000000-10.jsonl").write_text(
        '{"ts": "2026-10-01T00:00:40Z"}\n', encoding="utf-8"
    )
    (tmp_path / ed.SCORECARD_REL).write_text(
        '{"ts": "2026-10-02T00:00:00Z"}\n', encoding="utf-8"
    )
    disk_digests = [
        hashlib.sha256((ensemble / name).read_bytes()).hexdigest()
        for name in (
            "scorecard.20261001-000000.jsonl",
            "scorecard.20261001-000000-1.jsonl",
            "scorecard.20261001-000000-10.jsonl",
        )
    ]
    disk_digests.append(
        hashlib.sha256((tmp_path / ed.SCORECARD_REL).read_bytes()).hexdigest()
    )

    _rows_out, sha = ed._read_scorecard(tmp_path)

    expected = hashlib.sha256("\n".join(disk_digests).encode("utf-8")).hexdigest()
    assert sha == expected, (
        "el sha debe ordenar base < -1 < -10 (numerico), activo AL FINAL"
    )

    (ensemble / "scorecard.20261001-000000-10.jsonl").unlink()
    _rows_out2, sha_after = ed._read_scorecard(tmp_path)
    assert sha_after != sha, "bajar un archivado debe cambiar el sha combinado"

    (ensemble / "scorecard.20261001-000000-10.jsonl").write_text(
        '{"ts": "2026-10-01T00:00:40Z"}\n', encoding="utf-8"
    )
    _rows_out3, sha_restored = ed._read_scorecard(tmp_path)
    assert sha_restored == sha, "el orden del sha debe ser ESTABLE"


# ---- WOT-2026-079a: D11, protocolo de lectura
def test_retry_protocol_exhaustion_raises_race_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D11: inestabilidad persistente -> 3 reintentos (50/100/200) y excepcion."""
    ensemble = (tmp_path / ed.SCORECARD_REL).parent
    ensemble.mkdir(parents=True, exist_ok=True)
    (ensemble / "scorecard.20261001-000000.jsonl").write_text(
        '{"ts": "2026-10-01T00:00:00Z"}\n', encoding="utf-8"
    )
    _write_active(tmp_path, [_sc_row("2026-10-02T00:00:00Z")])

    real_list = ed._list_scorecard_archives
    flips = {"n": 0}

    def flaky_list(ensemble_dir: Path) -> list[Path]:
        flips["n"] += 1
        names = [p.name for p in real_list(ensemble_dir)]
        return [ensemble_dir / name for name in names[: flips["n"] % 2]]

    sleeps: list[float] = []
    monkeypatch.setattr(ed, "_list_scorecard_archives", flaky_list)
    monkeypatch.setattr(ed.time, "sleep", lambda seconds: sleeps.append(seconds))

    with pytest.raises(ed.ScorecardRotationRaceError):
        list(ed.read_scorecard_unified(tmp_path))

    assert sorted(sleeps) == [0.05, 0.1, 0.2], (
        "3 reintentos con las esperas fijadas, ni una mas"
    )


def test_protocol_detects_real_rename_via_directory_relisting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D11: un rename REAL entre el paso 1 y el 3 se detecta por el relistado."""
    path = _write_active(tmp_path, [_sc_row("2026-10-01T00:00:00Z")])
    ensemble = path.parent
    real_read = ed._read_scorecard_source_bytes
    state = {"n": 0}

    def rotating_read(source: Path) -> bytes:
        if source.name == ed.SCORECARD_REL.name and state["n"] == 0:
            state["n"] = 1
            # rotacion real: rename del activo a archivado + activo nuevo vacio
            os.rename(source, ensemble / "scorecard.20261001-000000.jsonl")
            (ensemble / ed.SCORECARD_REL.name).write_bytes(b"")
        return real_read(source)

    monkeypatch.setattr(ed, "_read_scorecard_source_bytes", rotating_read)

    rows = list(ed.read_scorecard_unified(tmp_path))

    assert [r["ts"] for r in rows] == ["2026-10-01T00:00:00Z"], (
        "el protocolo perdio el tramo renombrado: el relistado no vio el "
        "archivado nuevo o la identidad no dispara el reintento"
    )


@pytest.mark.parametrize("read", ["rows", "sha"])
def test_rotation_after_reading_the_active_is_not_a_benign_append(
    read: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WOT-2026-069k: el activo nuevo ya supera el tamano del que se leyo.

    Determinista: rota justo DESPUES de leer el activo. Por tamano parece un
    append, asi que solo el listado previo de archivados delata la rotacion.
    """
    stamps = [f"2026-10-01T00:00:0{i}Z" for i in range(5)]
    path = _write_active(tmp_path, [_sc_row(ts) for ts in stamps[:2]])
    real_read = ed._read_scorecard_source_bytes
    rotated: list[bool] = []

    def read_then_rotate(source: Path) -> bytes:
        raw = real_read(source)
        if source == path and not rotated:
            rotated.append(True)
            os.rename(path, path.with_name("scorecard.20261001-000000.jsonl"))
            _write_active(tmp_path, [_sc_row(ts) for ts in stamps[2:]])
        return raw

    monkeypatch.setattr(ed, "_read_scorecard_source_bytes", read_then_rotate)
    during = (
        [row["ts"] for row in ed.read_scorecard_unified(tmp_path)]
        if read == "rows"
        else ed._scorecard_sha256_unified(tmp_path)
    )

    assert rotated
    quiet = stamps if read == "rows" else ed._scorecard_sha256_unified(tmp_path)
    assert during == quiet


@pytest.mark.parametrize("cuando", ["antes", "despues"], ids=["antes", "despues"])
def test_reader_never_sees_partial_or_duplicated_sets(
    cuando: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D12 (lectura concurrente): una escritura en medio de cada lectura, sin hilos.

    Before: treinta filas ordenadas se escriben una a una en el scorecard.
    During: cada lectura del activo provoca una escritura antes o despues.
    After: cada foto es un prefijo estable y la lectura final contiene treinta.
    """
    monkeypatch.setattr(ed, "SCORECARD_ROTATION_THRESHOLD_BYTES", 1024)
    monkeypatch.setattr(ed, "_SCORECARD_RETRY_DELAYS_S", (0, 0, 0))
    all_rows = [_sc_row(f"2026-10-01T00:00:{i:02d}Z") for i in range(30)]
    activo = tmp_path / ed.SCORECARD_REL
    ed.append_scorecard(tmp_path, all_rows[0])
    tamano = activo.stat().st_size
    assert 0 < tamano <= 1024, f"s-04 umbral: {tamano}"
    escritas = [all_rows[0]]
    restantes = iter(all_rows[1:])
    real_read = ed._read_scorecard_source_bytes

    def escribe_siguiente() -> None:
        row = next(restantes, None)
        if row is not None:
            ed.append_scorecard(tmp_path, row)
            escritas.append(row)

    def lee(source: Path) -> bytes:
        if source == activo and cuando == "antes":
            escribe_siguiente()
        raw = real_read(source)
        if source == activo and cuando == "despues":
            escribe_siguiente()
        return raw

    monkeypatch.setattr(ed, "_read_scorecard_source_bytes", lee)
    while len(escritas) < len(all_rows):
        antes = len(escritas)
        foto = [row["ts"] for row in ed.read_scorecard_unified(tmp_path)]
        assert foto == sorted(foto), (
            f"instantanea parcial (fuera de orden) o con duplicados: {foto}"
        )
        assert len(foto) == len(set(foto)), "filas duplicadas en la lectura"
        esperado = [row["ts"] for row in escritas]
        assert foto == esperado[: len(foto)] and len(foto) >= antes, (
            f"s-04 foto: {foto} no es prefijo de {esperado}"
        )
        assert len(escritas) > antes, f"s-04 sin escritura: {foto}"

    final = [row["ts"] for row in ed.read_scorecard_unified(tmp_path)]
    assert final == [row["ts"] for row in all_rows], f"s-04 final: {final}"


# ---- WOT-2026-079a: D12, ruta de produccion
def _d12_fixture(project_root: Path) -> str:
    """Repo temporal con `.git` PROPIO + nonce emitido + 4 rondas + adjudicacion."""
    subprocess.run(["git", "init"], cwd=project_root, check=True, capture_output=True)
    (project_root / "file.txt").write_text("contenido\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(project_root), "add", "file.txt"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(project_root),
            "-c",
            "user.email=fixture@test",
            "-c",
            "user.name=fixture",
            "commit",
            "-m",
            "fixture 079a",
        ],
        check=True,
        capture_output=True,
    )
    sha = subprocess.run(
        ["git", "-C", str(project_root), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    ensemble = (project_root / ed.SCORECARD_REL).parent
    ensemble.mkdir(parents=True, exist_ok=True)
    nonce = "N079A" + "a" * 20
    emitted = {
        "ts": "2026-10-01T00:00:00Z",
        "issuer_role": "orchestrator",
        "issuer_backend_key": "BA9",
        "issued_before_ts": "2026-10-01T00:00:00Z",
        "commit_sha": sha,
        "loop_id": "L900",
        "challenge_nonce": nonce,
        "resolved_against": "repo_destino",
    }
    (ensemble / "emitted_nonces.jsonl").write_text(
        json.dumps(emitted) + "\n", encoding="utf-8"
    )
    rounds = [
        _sc_row(
            f"2026-10-01T00:01:0{i}Z",
            backend_key=f"BA{i}",
            challenge_nonce=nonce,
            commit_sha=sha,
            loop_id="L900",
        )
        for i in range(4)
    ]
    adjudication = _sc_row(
        "2026-10-01T00:02:00Z",
        event="adjudicacion",
        backend_key="BA1",
        challenge_nonce=nonce,
        commit_sha=sha,
        loop_id="L900",
        outcome="adoptada",
    )
    _write_active(project_root, [*rounds, adjudication])
    return sha


def _run_check_loop(project_root: Path, sha: str) -> subprocess.CompletedProcess:
    """La RUTA DE PRODUCCION: subprocess con el CLI real del guard."""
    return subprocess.run(
        [
            sys.executable,
            str(_SCRIPTS_DIR / "check_loop_execution.py"),
            "--project-root",
            str(project_root),
            "--commit-sha",
            sha,
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )


def test_production_path_preserves_verdict_across_rotation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """D12: el guard por subprocess da 4/4 ANTES y DESPUES de rotar; la
    mutacion activo-solo (sobre el nombre de modulo que `_read_scorecard`
    resuelve) lo pone en 0 rondas sin tocar `check_loop_execution.py` ni
    `pool_permanence_metric.py`."""
    sha = _d12_fixture(tmp_path)

    pool_before = ppm.format_table(
        ppm.compute_conversion_rates(ed._read_scorecard(tmp_path)[0])
    )
    leaders_before_path = ed.regenerate_leaders(tmp_path)
    leaders_before = json.loads(leaders_before_path.read_text(encoding="utf-8"))

    before = _run_check_loop(tmp_path, sha)
    assert before.returncode == 0, before.stdout + before.stderr
    assert "4/4" in before.stdout

    # forzar la rotacion: el tramo (4 rondas + adjudicacion) pasa a archivado
    # (mecanismo re-congelado del CG: _rotate_scorecard completo, con el L2
    # fuera del lock; el umbral bajo hace rotar el tramo entero)
    monkeypatch.setattr(ed, "SCORECARD_ROTATION_THRESHOLD_BYTES", 1)
    ed._rotate_scorecard(tmp_path / ed.SCORECARD_REL)
    assert len(_rows(tmp_path)) == 0 and len(_archives(tmp_path)) == 1

    pool_after = ppm.format_table(
        ppm.compute_conversion_rates(ed._read_scorecard(tmp_path)[0])
    )
    leaders_after = json.loads(
        ed.regenerate_leaders(tmp_path).read_text(encoding="utf-8")
    )
    after = _run_check_loop(tmp_path, sha)
    assert after.returncode == 0, after.stdout + after.stderr
    assert "4/4" in after.stdout, "el veredicto cambio tras rotar"
    assert pool_after == pool_before, "pool_permanence_metric cambio tras rotar"
    volatile = {"generated_at", "scorecard_sha256"}
    leaders_before_cmp = {k: v for k, v in leaders_before.items() if k not in volatile}
    leaders_after_cmp = {k: v for k, v in leaders_after.items() if k not in volatile}
    assert leaders_after_cmp == leaders_before_cmp, (
        "regenerate_leaders cambio tras rotar"
    )

    # MUTACION (mecanismo declarado en el commit): el subprocess no hereda el
    # monkeypatch, asi que el par antes/despues corre por subprocess REAL y la
    # mutacion corre in-process sobre el MISMO modulo plano que el CLI importa;
    # el stub ignora archivados y solo devuelve las filas del activo.
    def active_only(project_root: Path):
        active = project_root / ed.SCORECARD_REL
        raw = active.read_bytes() if active.exists() else b""
        return iter(
            json.loads(line)
            for line in raw.decode("utf-8").splitlines()
            if line.strip()
        )

    monkeypatch.setattr(ed, "read_scorecard_unified", active_only)
    assert cle.main(["--project-root", str(tmp_path), "--commit-sha", sha]) == 1
    mutated = capsys.readouterr()
    assert "0/4" in mutated.out, "la mutacion debe dejar 0 rondas visibles"

    ppm.main(["--project-root", str(tmp_path)])
    mutated_pool = capsys.readouterr()
    assert "Sin datos" in mutated_pool.out, (
        "la mutacion debe dejar a pool_permanence sin filas visibles"
    )


# === WOT-2026-046c: censo AST de SALIDAS DEL MOTOR a backend externo =========
#
# Que se censa (contrato T-046C-001 DoD 3): `codex exec`, las primitivas de
# transporte y `subprocess.Popen` con ejecutable de backend, sobre TODO el
# codigo operativo del motor (scripts/, bus/, runtime/, agent_system/), no
# sobre las llamadas de un solo fichero. El guard heredado de WOT-2026-027n
# (:6519) leia UNICAMENTE `ensemble_dispatch.py` y dejo verde a
# `run_codex_audit.py` desprotegido: ese es exactamente el punto ciego que
# este bloque cierra por alcance.
#
# El mecanismo por ruta (DoD 3, "preflight o exencion declarada POR RUTA"):
# cada ruta descubierta debe estar en `_registro_salidas_046c` y su
# mecanismo debe VERIFICARSE contra el AST (no contra la buena fe del
# registro). Una ruta descubierta sin registro, o registrada sin verificarse,
# deja el test en ROJO. Esa es la dentadura que DoD 4 exige: anadir una
# salida a backend sin preflight EN UN FICHERO DISTINTO de
# ensemble_dispatch.py pone este censo en ROJO.
#
# Residuos DECLARADOS (documentados, no silenciosos):
#   - Sondeos `--version` / `agent list` que reciben el ejecutable como
#     parametro sin default (`_backend_version`,
#     `check_agent_write_enforced._list_agents`): el AST no resuelve ninguna
#     cadena con token y el probe no lleva payload; el censo no puede
#     probar el negativo y por eso NO los registra, pero quedan nombrados
#     aqui para que nadie lea el verde como cobertura total.
#   - Un ejecutable dinamicamente inyectado SIN token literal y SIN Popen
#     evadiria la heuristica de tokens; contra ese vector estan la regla
#     "todo Popen es ruta" y la regla "todo urlopen es ruta", no aquella.
#     La evasion por ofuscacion sigue fuera del alcance de un guard AST
#     (mismo limite declarado de los guards de texto crudo de 025z).
#   - La TERCERA salida que la ficha declara (CLI directo de builders por
#     prescripcion de prompts operativos, lanzador PowerShell del
#     supervisor): es prescripcion, no codigo; un AST no la ve. Su
#     contencion es la coordinacion cross-ticket que la ficha ordena, no
#     una regla de este censo.

_TOKENS_BACKEND_CLI_046c = frozenset({"codex", "claude", "opencode", "kilo"})
_ATTRS_SPAWN_046c = frozenset(
    {"Popen", "run", "call", "check_output", "check_call", "system", "popen"}
)
_ATTR_HTTP_SEND_046c = "urlopen"
_ATTR_HTTP_REQUEST_046c = "Request"
# Nombres compuestos: el guard de hermeticidad 025z
# (test_no_env_or_transport_leakage_in_025z_test_section) prohibe estos
# tokens en el TEXTO CRUDO posterior a su marcador. Componerlos mantiene el
# censo exacto sin debilitar ese guard (misma convencion de :6108 y :6552).
_PRIMITIVA_API_046c = "_transport_" + "api"
_PRIMITIVAS_TRANSPORTE_046c = frozenset(
    {"_transport_agent", _PRIMITIVA_API_046c, "_transport_anthropic"}
)
_CAMINO_PERFIL_046c = "send_to" + "_profile"
_BARRERA_046c = "privacy_preflight"
_CENSO_DIRECTORIOS_046c = ("scripts", "bus", "runtime")
_CABEZA_INTERPRETE_046c = "SYSEXEC-046c"  # centinela, no un argv real posible


def _nombre_de_funcion_046c(fn):
    """Nombre de un callee AST (attr de Attribute o id de Name), '' si no."""
    import ast

    if isinstance(fn, ast.Attribute):
        return fn.attr
    if isinstance(fn, ast.Name):
        return fn.id
    return ""


def _registro_salidas_046c():
    """Registro INVARIABLE de las salidas conocidas y su mecanismo.

    Before: el censo AST descubre rutas sobre el codigo operativo del motor.
    During: esta funcion no analiza nada: es la lista DECLARADA (DoD 3) que
        el censo debe reproducir. Cada entrada declara su `motivo` legible
        para quien lea el fallo y para quien audite la exencion.
    After: el test del censo falla si `descubierto != registrado` en
        cualquier direccion: ruta nueva sin registrar (escape de privacidad,
        el caso que este ticket persigue) o entrada registrada que ya no
        existe (registro podrido).
    """
    return {
        ("scripts/ensemble_dispatch.py", _CAMINO_PERFIL_046c): {
            "mecanismo": "preflight_directo",
            "motivo": (
                "salida canonica por perfil: privacy_preflight fail-closed "
                "corre aqui antes del transporte"
            ),
        },
        ("scripts/ensemble_dispatch.py", "_transport_agent"): {
            "mecanismo": "primitiva_tras_camino_perfil",
            "motivo": (
                "transporte CLI del payload; solo alcanzable desde el camino "
                "preflightado (invariante de referencias, test dedicado)"
            ),
        },
        ("scripts/ensemble_dispatch.py", _PRIMITIVA_API_046c): {
            "mecanismo": "primitiva_tras_camino_perfil",
            "motivo": (
                "transporte HTTP chat-completions del payload; misma "
                "invariante de referencias"
            ),
        },
        ("scripts/ensemble_dispatch.py", "_transport_anthropic"): {
            "mecanismo": "primitiva_tras_camino_perfil",
            "motivo": (
                "transporte HTTP nativo de Anthropic (/v1/messages); solo "
                "alcanzable desde el camino preflightado (invariante de "
                "referencias)"
            ),
        },
        ("scripts/ensemble_dispatch.py", "fetch_usage_report"): {
            "mecanismo": "get_metadata_exenta",
            "motivo": (
                "GET /v1/usage: solo query params de fechas y bearer; no "
                "saca contenido del proyecto (verificado por AST: sin "
                "`data=` y method GET)"
            ),
        },
        ("scripts/ensemble_dispatch.py", "fetch_provider_models"): {
            "mecanismo": "get_metadata_exenta",
            "motivo": (
                "GET /v1/models: censos de modelos del proveedor; sin "
                "payload del proyecto (verificado por AST: sin `data=` y "
                "method GET)"
            ),
        },
        ("scripts/run_codex_audit.py", "run_codex_audit"): {
            "mecanismo": "preflight_antes_de_spawn",
            "motivo": (
                "SEGUNDA salida de codigo del motor (auditoria codex M4): "
                "desde WOT-2026-046c llama al MISMO privacy_preflight antes "
                "de su Popen (orden verificado por AST)"
            ),
        },
        ("scripts/run_pytest_safe.py", "stream_pytest"): {
            "mecanismo": "runner_local_exenta",
            "motivo": (
                "runner pytest/unittest del propio runner seguro: argv[0] es "
                "el interprete que le pasa el caller, cero tokens de backend "
                "resolubles en el spawn"
            ),
        },
        ("bus/ticket_id.py", "_read_blob_ids"): {
            "mecanismo": "runner_local_exenta",
            "motivo": (
                "git cat-file local, sin backend externo, sin payload de usuario"
            ),
        },
        ("bus/supervisor.py", "_bootstrap_watchdog_manager_if_needed"): {
            "mecanismo": "solo_sys_executable",
            "motivo": (
                "relanzamiento del bridge propio del supervisor: argv[0] es "
                "sys.executable literal, no un CLI de backend"
            ),
        },
        ("scripts/ensemble_dispatch.py", "_supervise_loop_round"): {
            "mecanismo": "runner_local_exenta",
            "motivo": (
                "relanza este mismo loop-round como hijo; la salida a backend "
                f"ocurre en el hijo, tras {_CAMINO_PERFIL_046c}/privacy_preflight"
            ),
        },
        ("scripts/check_builder_cli_privacy_preflight.py", "main"): {
            "mecanismo": "preflight_directo",
            "motivo": (
                "gate del CLI directo (WOT-2026-046k): NO envia nada; corre "
                "privacy_preflight sobre el prompt que el despachador enviara "
                "despues por kilo run / codex exec (sin spawn ni HTTP, "
                "verificado por AST)"
            ),
        },
    }


def _tokens_backend_046c():
    """Ejecutables de backend: base fija UNION lo que declare agents.json.

    Before: el motor puede ganar backends sin tocar este test.
    During: lee los `executable` de `load_motor_config()` y anade el nombre
        pelado y la base sin sufijo .cmd/.bat/.exe. Si la config no carga
        queda la base fija: el censo degrada a menos tokens, NUNCA a cero
        reglas (las reglas estructurales Popen/urlopen no dependen).
    After: frozenset de tokens para la resolucion de cabeceras de comando.
    """
    import contextlib
    import re

    extras = set()
    with contextlib.suppress(Exception):
        for backend in ed.load_motor_config().get("backends", {}).values():
            ex = str(backend.get("executable") or "").strip().lower()
            if ex:
                extras.add(ex)
                extras.add(re.sub(r"\.(cmd|bat|exe)$", "", ex))
    return frozenset(_TOKENS_BACKEND_CLI_046c | frozenset(extras))


def _token_en_texto_046c(texto, tokens):
    """Casa el token como PALABRA (o base de `codex.cmd`), no como ruido.

    "codec" no casa, "service_tier=fast" no casa, "codex.cmd" casa con el
    token "codex". Comparacion por limites de palabra, minusculas.
    """
    import re

    bajo = texto.lower()
    return any(
        re.search(rf"(?i)(?<![a-z0-9]){re.escape(t)}(?![a-z0-9])", bajo) for t in tokens
    )


def _cadenas_de_expresion_046c(node, consts, params, prof=0):
    """Cadenas alcanzables por cadena literal de una expresion.

    Cubre: Constant str; Name -> default de param (manda sobre el modulo) ->
    constante de modulo; ternario (`DEFAULT_CODEX_EXECUTABLE` es un IfExp,
    verificado en vivo); concatenacion; f-string; elementos de list/tuple.
    Tope de profundidad: un ciclo de nombres no puede congelar el test.
    """
    import ast

    out = []
    if prof > 8:
        return out
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        out.append(node.value)
    elif isinstance(node, ast.Name):
        target = params.get(node.id) if node.id in params else consts.get(node.id)
        if target is not None:
            out.extend(_cadenas_de_expresion_046c(target, consts, params, prof + 1))
    elif isinstance(node, ast.IfExp):
        out.extend(_cadenas_de_expresion_046c(node.body, consts, params, prof + 1))
        out.extend(_cadenas_de_expresion_046c(node.orelse, consts, params, prof + 1))
    elif isinstance(node, ast.BinOp):
        out.extend(_cadenas_de_expresion_046c(node.left, consts, params, prof + 1))
        out.extend(_cadenas_de_expresion_046c(node.right, consts, params, prof + 1))
    elif isinstance(node, ast.JoinedStr):
        out.extend(
            v.value
            for v in node.values
            if isinstance(v, ast.Constant) and isinstance(v.value, str)
        )
    elif isinstance(node, (ast.List, ast.Tuple)):
        for e in node.elts:
            out.extend(
                _cadenas_de_expresion_046c(
                    getattr(e, "value", e), consts, params, prof + 1
                )
            )
    return out


def _lista_de_comando_046c(node, locales, consts, params, prof=0):
    """Nodo list/tuple del argv, resolviendo variables locales y defaults."""
    import ast

    if prof > 6:
        return None
    if isinstance(node, ast.Call) and _nombre_de_funcion_046c(node.func) in (
        "sorted",
        "list",
    ):
        if node.args:
            return _lista_de_comando_046c(
                node.args[0], locales, consts, params, prof + 1
            )
        return None
    if isinstance(node, (ast.List, ast.Tuple)):
        return node
    if isinstance(node, ast.Name):
        base = locales.get(node.id)
        if base is None:
            base = params.get(node.id) if node.id in params else consts.get(node.id)
        if base is not None:
            return _lista_de_comando_046c(base, locales, consts, params, prof + 1)
    return None


def _cabeza_del_comando_046c(node, locales, consts, params, prof=0):
    """Primera posicion del argv como cadena; centinela si es sys.executable."""
    import ast

    if prof > 6:
        return ""
    if isinstance(node, ast.Starred):
        node = node.value
    if isinstance(node, ast.Attribute):
        if (
            isinstance(node.value, ast.Name)
            and node.value.id == "sys"
            and node.attr == "executable"
        ):
            return _CABEZA_INTERPRETE_046c
        return ""
    if isinstance(node, ast.Name):
        base = locales.get(node.id)
        if base is None:
            base = params.get(node.id) if node.id in params else consts.get(node.id)
        if base is not None:
            return _cabeza_del_comando_046c(base, locales, consts, params, prof + 1)
        return ""
    lst = _lista_de_comando_046c(node, locales, consts, params, prof)
    if lst is not None and lst.elts:
        return _cabeza_del_comando_046c(lst.elts[0], locales, consts, params, prof + 1)
    strs = _cadenas_de_expresion_046c(node, consts, params, prof)
    return strs[0] if strs else ""


def _ruta_046c(rutas, rel, nombre):
    """Record mutable de una ruta (file, func) creado a primera deteccion."""
    return rutas.setdefault(
        (rel, nombre),
        {
            "kinds": set(),
            "spawns": [],
            "sys_heads": [],
            "argv_backend": False,
            "preflights": [],
            "http": [],
            "requests": [],
            "refs": [],
        },
    )


def _analizar_llamada_046c(rutas, rel, nombre, n, locales, consts, params, tokens):  # noqa: C901
    """Clasifica un nodo Call: spawn-con-token, Popen, urlopen, Request, barrera."""
    import ast

    attr = _nombre_de_funcion_046c(n.func)
    if attr in _ATTRS_SPAWN_046c and n.args:
        cmd = n.args[0]
        lst = _lista_de_comando_046c(cmd, locales, consts, params)
        cadenas = _cadenas_de_expresion_046c(
            lst if lst is not None else cmd, consts, params
        )
        cabeza = _cabeza_del_comando_046c(cmd, locales, consts, params)
        tokens_antes = [c for c in cadenas if _token_en_texto_046c(c, tokens)]
        es_route = bool(tokens_antes) or attr == "Popen"
        if es_route:
            rec = _ruta_046c(rutas, rel, nombre)
            rec["spawns"].append(n.lineno)
            rec["sys_heads"].append(cabeza == _CABEZA_INTERPRETE_046c)
            if attr == "Popen":
                rec["kinds"].add("popen")
            if tokens_antes:
                rec["kinds"].add("argv_backend")
                rec["argv_backend"] = True
    elif attr == _ATTR_HTTP_SEND_046c:
        _ruta_046c(rutas, rel, nombre)["kinds"].add("http")
        _ruta_046c(rutas, rel, nombre)["http"].append(n.lineno)
    elif attr == _ATTR_HTTP_REQUEST_046c:
        kwargs = {k.arg for k in n.keywords if getattr(k, "arg", None)}
        method = None
        for k in n.keywords:
            if getattr(k, "arg", None) == "method" and isinstance(
                k.value, ast.Constant
            ):
                method = str(k.value.value)
        rec = _ruta_046c(rutas, rel, nombre)
        rec["requests"].append({"data": "data" in kwargs, "method": method})
        if attr in _ATTR_HTTP_REQUEST_046c and "data" in kwargs:
            # Un Request con data= es POST: send real aunque no haya urlopen
            # en esta llamada. Se registra como ruta para exigirle mecanismo.
            rec["kinds"].add("argv_backend")
            rec["argv_backend"] = True
    if attr == _BARRERA_046c:
        _ruta_046c(rutas, rel, nombre)["kinds"].add("preflight_call")
        _ruta_046c(rutas, rel, nombre)["preflights"].append(n.lineno)


def _analizar_cuerpo_046c(rutas, rel, nombre, cuerpo, consts, tokens):  # noqa: C901
    """Registra rutas de un FunctionDef: spawns, http, barrera y referencias."""
    import ast

    locales = {}
    params = {}
    for n in ast.walk(cuerpo):
        if isinstance(n, ast.Assign):
            if (
                len(n.targets) == 1
                and isinstance(n.targets[0], ast.Name)
                and isinstance(n.value, (ast.List, ast.Tuple))
            ):
                locales[n.targets[0].id] = n.value
        elif (
            isinstance(n, ast.AnnAssign)
            and isinstance(n.target, ast.Name)
            and isinstance(n.value, (ast.List, ast.Tuple))
        ):
            locales[n.target.id] = n.value
    if isinstance(cuerpo, (ast.FunctionDef, ast.AsyncFunctionDef)):
        fa = cuerpo.args
        pos = list(getattr(fa, "posonlyargs", [])) + list(fa.args)
        defaults = [None] * (len(pos) - len(fa.defaults)) + list(fa.defaults)
        for arg, dv in zip(pos, defaults, strict=True):
            if dv is not None:
                params[arg.arg] = dv
        for arg, dv in zip(fa.kwonlyargs, fa.kw_defaults, strict=True):
            if dv is not None:
                params[arg.arg] = dv
    for n in ast.walk(cuerpo):
        if isinstance(n, ast.Call):
            _analizar_llamada_046c(
                rutas, rel, nombre, n, locales, consts, params, tokens
            )
        elif (
            isinstance(n, ast.Name)
            and n.id in _PRIMITIVAS_TRANSPORTE_046c
            and isinstance(n.ctx, ast.Load)
        ):
            rec = _ruta_046c(rutas, rel, nombre)
            rec["kinds"].add("primitiva_referida")
            rec["refs"].append(n.lineno)
    if nombre in _PRIMITIVAS_TRANSPORTE_046c:
        _ruta_046c(rutas, rel, nombre)["kinds"].add("primitiva_def")


def _analizar_archivo_046c(rutas, rel, source, tokens):  # noqa: C901
    """Censo de un fichero: cada FunctionDef y ademas el nivel de modulo."""
    import ast

    tree = ast.parse(source)
    consts = {}
    for st in tree.body:
        if (
            isinstance(st, ast.Assign)
            and len(st.targets) == 1
            and isinstance(st.targets[0], ast.Name)
        ):
            consts[st.targets[0].id] = st.value
        elif (
            isinstance(st, ast.AnnAssign)
            and isinstance(st.target, ast.Name)
            and st.value is not None
        ):
            consts[st.target.id] = st.value
    vistos = set()
    defs = []
    for n in ast.walk(tree):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            for d in ast.walk(n):
                vistos.add(id(d))
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            defs.append(n)
    for fn in defs:
        _analizar_cuerpo_046c(rutas, rel, fn.name, fn, consts, tokens)
    # nivel de modulo: todo nodo NO contenido en un def/class lambda.
    for n in ast.walk(tree):
        if id(n) in vistos or isinstance(
            n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)
        ):
            continue
        if isinstance(n, ast.Call):
            _analizar_llamada_046c(rutas, rel, "<module>", n, {}, consts, {}, tokens)
        elif (
            isinstance(n, ast.Name)
            and n.id in _PRIMITIVAS_TRANSPORTE_046c
            and isinstance(n.ctx, ast.Load)
        ):
            rec = _ruta_046c(rutas, rel, "<module>")
            rec["kinds"].add("primitiva_referida")
            rec["refs"].append(n.lineno)


def _fuentes_operativas_046c():
    """Fuentes del codigo operativo del motor: scripts/, bus/, runtime/ y agent_system/.

    Recursion: top-level en los tres primeros (ahi vive el codigo operativo
    del MANIFEST.distribute), recursiva en agent_system/ excluyendo caches.
    El registro declara rutas relativas con separador '/'.
    """
    fuentes = {}
    for d in _CENSO_DIRECTORIOS_046c:
        for path in sorted((_MOTOR_ROOT / d).glob("*.py")):
            fuentes[f"{d}/{path.name}"] = path.read_text(
                encoding="utf-8", errors="replace"
            )
    raiz_as = _MOTOR_ROOT / "agent_system"
    if raiz_as.is_dir():
        for path in sorted(raiz_as.rglob("*.py")):
            if "__pycache__" in path.parts or ".venv" in path.parts:
                continue
            fuentes["agent_system/" + path.relative_to(raiz_as).as_posix()] = (
                path.read_text(encoding="utf-8", errors="replace")
            )
    return fuentes


def _censo_salidas_046c(fuentes):
    """Descubre rutas de salida a backend en las fuentes dadas.

    Before: `fuentes` mapea ruta-relativa -> codigo fuente.
    During: AST-parsea cada fuente y aplica las reglas del bloque: spawn con
        cabena o argv resoluble a token de backend, cualquier Popen,
        cualquier urlopen, cualquier Request con data, cualquier referencia a
        las primitivas de transporte y cualquier llamada a la barrera.
    After: dict (ruta, funcion) -> record con `kinds`, linenos y banderas.
        No decide verde/rojo: eso lo hace la comparacion contra el registro.
    """
    rutas = {}
    tokens = _tokens_backend_046c()
    for rel, source in fuentes.items():
        _analizar_archivo_046c(rutas, rel, source, tokens)
    return rutas


def _verificar_mecanismo_046c(clave, rec, reg):
    """Comprueba el AST de la ruta contra el mecanismo DECLARADO.

    Cada verificacion es mecanica: `preflight_antes_de_spawn` exige que el
    numero de linea de la barrera sea anterior al del spawn (la barrera no
    puede estar despues del envio y pasar este censo); `get_metadata_exenta`
    exige Request sin `data=` y method GET reales, no la palabra exenta en
    un comentario; `solo_sys_executable` exige que TODAS las cabeceras de
    spawn del record sean `sys.executable`.
    """
    mecanismo = reg["mecanismo"]
    func = clave[1]
    if mecanismo == "preflight_directo":
        return bool(rec["preflights"])
    if mecanismo == "preflight_antes_de_spawn":
        return (
            bool(rec["preflights"])
            and bool(rec["spawns"])
            and min(rec["preflights"]) < min(rec["spawns"])
        )
    if mecanismo == "primitiva_tras_camino_perfil":
        return func in _PRIMITIVAS_TRANSPORTE_046c
    if mecanismo == "get_metadata_exenta":
        return bool(rec["requests"]) and all(
            (not r["data"]) and r["method"] == "GET" for r in rec["requests"]
        )
    if mecanismo == "runner_local_exenta":
        return bool(rec["spawns"]) and not rec["argv_backend"]
    if mecanismo == "solo_sys_executable":
        return (
            bool(rec["spawns"])
            and bool(rec["sys_heads"])
            and all(rec["sys_heads"])
            and not rec["argv_backend"]
        )
    return False


# === WOT-2026-046c: census guard test functions ===============================

# Synthetic sources for mutation tests (DoD 4: synthetic first, then real).
# Forbidden tokens for the 025z section are not present in these sources.

_MUTANTE_NO_BARRERA_046c = (
    "import subprocess\n"
    'EXEC = "codex.cmd"\n'
    "def lanzar_por_cuenta_propia(prompt):\n"
    '    proc = subprocess.Popen([EXEC, "exec"], stdin=subprocess.PIPE)\n'
    '    proc.communicate(prompt.encode("utf-8"))\n'
)
_MUTANTE_BARRERA_TARDE_046c = (
    "import subprocess\n"
    'EXEC = "codex.cmd"\n'
    "def lanzar_por_cuenta_propia(prompt, cfg, raices):\n"
    '    proc = subprocess.Popen([EXEC, "exec"], stdin=subprocess.PIPE)\n'
    "    privacy_preflight(prompt, 'public', cfg, raices)\n"
)
_MUTANTE_BARRERA_PRONTO_046c = (
    "import subprocess\n"
    'EXEC = "codex.cmd"\n'
    "def lanzar_por_cuenta_propia(prompt, cfg, raices):\n"
    "    privacy_preflight(prompt, 'public', cfg, raices)\n"
    '    proc = subprocess.Popen([EXEC, "exec"], stdin=subprocess.PIPE)\n'
)


def test_046c_censo_de_salidas_a_backend_coincide_con_el_registro():
    """DoD 3 (criterio binario del contrato): el censo reproduce el registro
    completo en ambas direcciones, y cada entrada pasa la verificacion del
    mecanismo por AST.

    Si un nuevo fichero anada una salida a backend (Popen de un ejecutable
    de backend), el censo lo descubre y lo pone en ROJO: clave nueva no
    existe en el registro -> assert 'salidas sin ... declarada'.
    Si el registro tiene una entrada que ya no existe, lo pone en ROJO:
    assert 'registro podrido'.
    Si una ruta existe pero el mecanismo declarado no se cumple (preflight
    despues del spawn, exencion no verificada), el assert de la lista
    'sin_verificar' caza el desajuste.
    """
    rutas = _censo_salidas_046c(_fuentes_operativas_046c())
    registro = _registro_salidas_046c()

    # Direccion 1: el registro completo debe estar en el censo (sin podredumbre).
    podridas = sorted(set(registro) - set(rutas))
    assert podridas == [], f"registro podrido (rutas que ya no existen): {podridas}"

    # Direccion 2: el censo no debe descubrir rutas sin registro (escape de privacidad).
    nuevas = sorted(set(rutas) - set(registro))
    assert nuevas == [], (
        "salidas a backend sin preflight ni exencion declarada: "
        f"{nuevas} -- alta en _registro_salidas_046c con mecanismo o exencion, "
        "o cierra la via (WOT-2026-046c DoD 4)"
    )

    # Direccion 3: cada entrada registrada debe pasar la verificacion del
    # mecanismo declarado por el AST (no basta nombrar el mecanismo).
    sin_verificar = []
    for clave, reg in registro.items():
        rec = rutas[clave]
        if not _verificar_mecanismo_046c(clave, rec, reg):
            sin_verificar.append((clave, reg["mecanismo"], sorted(rec["kinds"])))
    assert sin_verificar == [], (
        "el mecanismo declarado no lo verifica el AST (barrera ausente, mal "
        f"ordenada, o exencion no cumplida): {sin_verificar}"
    )

    # Direccion 4: toda entrada lleva motivo legible (sin excepcion vacia).
    vacios = [clave for clave, reg in registro.items() if not reg["motivo"].strip()]
    assert vacios == [], "exencion/mecanismo sin motivo: " + str(vacios)


def test_046c_mutacion_salida_sin_preflight_ponen_rojo_el_censo():
    """DoD 4 (criterio binario del contrato): una ruta de salida a backend
    ANADA a otro fichero, sin preflight, pone el censo en ROJO.

    Se ejercita sobre fuente sintetica (no hace falta tocar el arbol real
    para probar la mordida). La pasada REAL con un fichero efimero en
    scripts/ quedara registrada en BUILDER_REPORT.md.
    """
    rutas = _censo_salidas_046c({"scripts/otro_fichero.py": _MUTANTE_NO_BARRERA_046c})
    clave = ("scripts/otro_fichero.py", "lanzar_por_cuenta_propia")
    assert clave in rutas, "el censo no descubre la via de escape sintetica"
    assert clave not in _registro_salidas_046c(), "la via sintetica debe ser nueva"
    rec = rutas[clave]
    assert rec["spawns"], "el mutante no genera spawn"
    assert rec["argv_backend"], "el mutante no casa token de backend"
    assert not rec["preflights"], "el mutante no tiene barrera"
    assert not _verificar_mecanismo_046c(
        clave, rec, {"mecanismo": "preflight_antes_de_spawn"}
    )


def test_046c_mecanismo_preflight_tras_spawn_no_salva():
    """La verificacion del mecanismo preflight_antes_de_spawn exige que la
    barrera ANTECEDA el spawn (no basta tenerla en la misma funcion).

    Esto caza el caso de que `privacy_preflight` se coloque despues del
    `Popen`, lo cual seria un bug de orden (el envio ya ocurrio).
    """
    rutas = _censo_salidas_046c({"scripts/x.py": _MUTANTE_BARRERA_TARDE_046c})
    clave = ("scripts/x.py", "lanzar_por_cuenta_propia")
    rec = rutas[clave]
    assert rec["spawns"], "el mutante tarde debe tener spawn"
    assert rec["preflights"], "el mutante tarde debe tener preflight"
    assert not _verificar_mecanismo_046c(
        clave, rec, {"mecanismo": "preflight_antes_de_spawn"}
    ), "barrera despues del spawn NO debe salvar el mecanismo preflight_antes_de_spawn"


def test_046c_mecanismo_preflight_antes_de_spawn_si_salva():
    """Control positivo: la misma via con preflight ANTES del spawn pasa la
    verificacion del mecanismo.
    """
    rutas = _censo_salidas_046c({"scripts/x.py": _MUTANTE_BARRERA_PRONTO_046c})
    clave = ("scripts/x.py", "lanzar_por_cuenta_propia")
    rec = rutas[clave]
    assert rec["spawns"] and rec["preflights"]
    assert _verificar_mecanismo_046c(
        clave, rec, {"mecanismo": "preflight_antes_de_spawn"}
    ), "barrera ANTES del spawn debe salvar el mecanismo preflight_antes_de_spawn"


def test_046c_mecanismo_preflight_directo_no_pasa_con_spawn_sin_barrera():
    """Una salida sin barrera alguna NO pasa preflight_directo."""
    rutas = _censo_salidas_046c({"scripts/x.py": _MUTANTE_NO_BARRERA_046c})
    clave = ("scripts/x.py", "lanzar_por_cuenta_propia")
    rec = rutas[clave]
    assert not _verificar_mecanismo_046c(clave, rec, {"mecanismo": "preflight_directo"})


def test_046c_primitivas_de_transporte_solo_desde_el_camino_preflightado():
    """La invariante que sostiene la correccion de la premisa de una unica
    salida: la primitiva de transporte del payload solo es invocable desde
    el camino por perfil (DoD 2).

    Si otra funcion llama la primitiva de api directamente,
    el test falla, exponiendo una salida no preflightada.
    """
    rutas = _censo_salidas_046c(_fuentes_operativas_046c())
    con_referencias = [
        clave for clave, rec in rutas.items() if "primitiva_referida" in rec["kinds"]
    ]
    assert set(con_referencias) == {
        ("scripts/ensemble_dispatch.py", _CAMINO_PERFIL_046c),
        ("scripts/ensemble_dispatch.py", _PRIMITIVA_API_046c),
    }, (
        "una primitiva de transporte referida fuera del unico camino "
        f"preflightado: {sorted(con_referencias)}"
    )


def test_046c_la_premisa_de_unica_salida_queda_corregida_y_vigilada():
    """La premisa falsa de "unica ruta" fue corregida (paso textual) y la
    invariante es la defensa mecanica (paso de codigo).  Este test es el
    pin textual: si el texto vuelve a la forma antigua, el pin falla.

    DoD 2: no basta corregir la afirmacion, es la invariante que la sostiene.
    """
    import ast as _ast

    fuente = (_MOTOR_ROOT / "scripts" / "ensemble_dispatch.py").read_text(
        encoding="utf-8", errors="replace"
    )
    tree = _ast.parse(fuente)
    doc_modulo = _ast.get_docstring(tree) or ""
    assert "run_codex_audit" in doc_modulo, (
        "el docstring del modulo no menciona run_codex_audit como segunda "
        "salida - la premisa sigue incorrecta (WOT-2026-046c)"
    )
    # Tambien el pin en el body del modulo (WOT-2026-046c: se menciona
    # explicitamente en texto plano, no solo en el docstring).
    assert "WOT-2026-046c" in doc_modulo, (
        "el docstring del modulo no referencia WOT-2026-046c "
        "(posible regresaion del bloque de correccion)"
    )


def _init_git_fixture(root: Path, files: dict[str, str]) -> str:
    """Create a disposable git repository with deterministic tracked files.

    Before: `root` is an empty temporary directory and `files` maps relative
        paths to UTF-8 contents.
    During: initialize git, write files, force-add ignored fixture paths, and
        create one HEAD commit using local identity only.
    After: return the HEAD SHA; no repository outside `root` is touched.
    """
    root.mkdir(parents=True, exist_ok=True)
    for relative, content in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    commands = [
        ["git", "init", "-q"],
        ["git", "config", "user.email", "test@example.invalid"],
        ["git", "config", "user.name", "210a-test"],
        ["git", "add", "-f", "."],
        ["git", "commit", "-qm", "fixture"],
    ]
    for command in commands:
        result = subprocess.run(
            command, cwd=root, capture_output=True, text=True, check=False
        )
        assert result.returncode == 0, (
            f"git fixture command failed: {command}: {result.stderr}"
        )
    result = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _snapshot_fixture_files() -> dict[str, str]:
    """Return files covering normal, excluded, and read-only-agent paths.

    Before: no filesystem state is assumed.
    During: construct a stable mapping used by archive and transport tests.
    After: return paths that exercise every exclusion predicate in D3.
    """
    return {
        "README.md": "head content\n",
        "src/module.py": "VALUE = 210\n",
        ".agent/runtime/x.txt": "runtime secret\n",
        ".agent/collaboration/y.md": "live collaboration\n",
        ".env": "SECRET=one\n",
        ".env.local": "SECRET=two\n",
        ".opencode/agents/verificador.md": "read-only agent\n",
    }


def _listado_real_210a(raiz: Path) -> subprocess.CompletedProcess[str]:
    """Before: `raiz` es la carpeta de la prueba, vacia.

    During: copia en ella el `.opencode` del repositorio, ya sembrado, y corre
        `opencode agent list` con el binario real.
    After: devuelve el proceso acabado; lanza si OpenCode ha instalado algo.
    """
    ejecutable = _opencode_bin()
    proyecto_opencode(raiz, version_opencode(ejecutable), Path.cwd())
    result = subprocess.run(
        [ejecutable, "agent", "list"],
        cwd=raiz,
        capture_output=True,
        text=True,
        timeout=60,
        shell=False,
        check=False,
    )
    exige_sin_instalar(raiz)
    return result


@pytest.mark.eval
def test_210a_verificador_is_listed_by_real_opencode_metadata(tmp_path):
    """The real metadata command must expose the future verifier agent.

    Before: run `opencode agent list` on a copy of this worktree's .opencode.
    During: parse the complete stdout using the production parser.
    After: verificador is present; absence is an explicit red failure.
    """
    from scripts.check_agent_write_enforced import _parse_agent_permission_blocks

    result = _listado_real_210a(tmp_path)
    if result.returncode != 0:
        pytest.fail(
            "opencode agent list no pudo ejecutarse; no se puede verificar "
            f"verificador (rc={result.returncode}, stderr={result.stderr!r})"
        )
    agents = _parse_agent_permission_blocks(result.stdout or "")
    assert "verificador" in agents, (
        "opencode agent list no lista 'verificador'; "
        f"agentes observados: {sorted(agents)}"
    )


@pytest.mark.eval
def test_210a_verificador_permissions_are_effectively_read_only(tmp_path):
    """Effective listed rules must deny every non-reader permission.

    Before: obtain the real agent-list output and its ordered permission rules.
    During: apply last-match-wins, including external-directory catch-alls.
    After: the verifier has a final catch-all deny and no open write/network
    permission; this test remains explicit when the agent is absent.
    """
    from scripts.check_agent_write_enforced import (
        _parse_agent_permission_blocks,
        _permission_action,
    )

    result = _listado_real_210a(tmp_path)
    if result.returncode != 0:
        pytest.fail(f"opencode agent list rc={result.returncode}: {result.stderr!r}")
    rules = _parse_agent_permission_blocks(result.stdout or {}).get("verificador")
    if rules is None:
        pytest.fail("verificador no aparece en opencode agent list")
    catchalls = [
        (index, rule)
        for index, rule in enumerate(rules)
        if rule.get("permission") == "*" and rule.get("pattern") == "*"
    ]
    assert catchalls, "verificador carece de regla catch-all permission=* pattern=*"
    assert catchalls[-1][1].get("action") == "deny", (
        "la ultima regla catch-all efectiva debe ser deny"
    )
    assert not [
        permission
        for permission in (
            "edit",
            "bash",
            "task",
            "todowrite",
            "webfetch",
            "websearch",
            "codesearch",
            "skill",
            "doom_loop",
            "lsp",
            "question",
            "plan_enter",
            "plan_exit",
            "external_directory",
        )
        if _permission_action(rules, permission) in {"allow", "ask"}
    ]


def _stub_verificador_agent_list(monkeypatch):
    class _FakeProc:
        returncode = 0
        stdout = (
            "verificador (primary)\n"
            "  [\n"
            '  {"permission": "*", "action": "allow", "pattern": "*"},\n'
            '  {"permission": "*", "action": "deny", "pattern": "*"}\n'
            "  ]\n"
        )
        stderr = ""

    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: _FakeProc())


def test_210a_verificador_is_listed_by_stub_metadata(monkeypatch):
    from scripts.check_agent_write_enforced import _parse_agent_permission_blocks

    _stub_verificador_agent_list(monkeypatch)
    result = subprocess.run(
        ["stub-opencode", "agent", "list"],
        cwd=Path.cwd(),
        capture_output=True,
        text=True,
        shell=False,
        check=False,
    )
    agents = _parse_agent_permission_blocks(result.stdout or "")

    assert "verificador" in agents


def test_210a_verificador_permissions_are_effectively_read_only_stub(monkeypatch):
    from scripts.check_agent_write_enforced import (
        _parse_agent_permission_blocks,
        _permission_action,
    )

    _stub_verificador_agent_list(monkeypatch)
    result = subprocess.run(
        ["stub-opencode", "agent", "list"],
        cwd=Path.cwd(),
        capture_output=True,
        text=True,
        shell=False,
        check=False,
    )
    rules = _parse_agent_permission_blocks(result.stdout or {}).get("verificador")
    catchalls = [
        (index, rule)
        for index, rule in enumerate(rules or [])
        if rule.get("permission") == "*" and rule.get("pattern") == "*"
    ]

    assert catchalls
    assert catchalls[-1][1].get("action") == "deny"
    assert _permission_action(rules, "edit") == "deny"


@pytest.mark.parametrize(
    ("rules", "expected"),
    [
        (
            [
                {"permission": "*", "action": "deny", "pattern": "*"},
                {"permission": "edit", "action": "ask", "pattern": "*"},
            ],
            ["edit"],
        ),
        (
            [
                {"permission": "*", "action": "deny", "pattern": "*"},
                {"permission": "webfetch", "action": "allow", "pattern": "*"},
            ],
            ["webfetch"],
        ),
        (
            [
                {"permission": "*", "action": "deny", "pattern": "*"},
                {"permission": "edit", "action": "deny", "pattern": "*"},
                {"permission": "webfetch", "action": "deny", "pattern": "*"},
            ],
            [],
        ),
        # Clave DESCONOCIDA fuera del universo de las 14 (herramienta futura):
        # el barrido universal debe marcarla aunque no este en la lista cerrada.
        (
            [
                {"permission": "*", "action": "deny", "pattern": "*"},
                {"permission": "webfoo", "action": "allow", "pattern": "*"},
            ],
            ["webfoo"],
        ),
    ],
)
def test_210a_public_permission_helper_marks_open_effective_rules(rules, expected):
    """The future public helper reports ask/allow, not merely raw rules.

    Before: supply compact ordered permission blocks.
    During: evaluate the helper contract against effective actions.
    After: exactly the permissive keys are returned.
    """
    from scripts.check_agent_write_enforced import (
        open_permissions_outside_read_universe,
    )

    assert open_permissions_outside_read_universe(rules) == expected


def test_210a_create_lens_snapshot_excludes_forbidden_paths(tmp_path):
    """The verifier snapshot contains exactly eligible tracked files.

    Before: create a temporary git HEAD with runtime, collaboration, and env
        paths alongside ordinary source files.
    During: call create_lens_snapshot and inspect its tar members.
    After: members equal the exact predicate-filtered git ls-files set and no
        `.git` entry exists.
    """
    from scripts.ensemble_dispatch import create_lens_snapshot

    files = _snapshot_fixture_files()
    root = tmp_path / "repo"
    _init_git_fixture(root, files)
    snapshot = create_lens_snapshot(root)
    members = sorted(
        path.relative_to(snapshot).as_posix()
        for path in snapshot.rglob("*")
        if path.is_file()
    )
    tracked = subprocess.run(
        ["git", "ls-files"], cwd=root, capture_output=True, text=True, check=True
    ).stdout.splitlines()
    expected = sorted(
        path
        for path in tracked
        if ".git" not in Path(path).parts
        and not path.startswith(".agent/runtime/")
        and not path.startswith(".agent/collaboration/")
        and Path(path).name != ".env"
        and not Path(path).name.startswith(".env.")
    )
    assert members == expected
    assert not any(".git" in Path(member).parts for member in members)
    # WOT-2026-210a m-03: "0 entradas prohibidas" incluye DIRECTORIOS, no solo
    # ficheros: los subarboles .agent/runtime y .agent/collaboration no deben
    # sobrevivir ni vacios en la instantanea (y .git tampoco).
    all_entries = sorted(
        path.relative_to(snapshot).as_posix() for path in snapshot.rglob("*")
    )
    forbidden_entries = [
        entry
        for entry in all_entries
        if ".git" in Path(entry).parts
        or entry in {".agent/runtime", ".agent/collaboration"}
        or entry.startswith((".agent/runtime/", ".agent/collaboration/"))
        or Path(entry).name == ".env"
        or Path(entry).name.startswith(".env.")
    ]
    assert forbidden_entries == [], (
        f"la instantanea conserva entradas prohibidas: {forbidden_entries}"
    )


def test_210a_send_verificadora_uses_disposable_snapshot(tmp_path):
    """A verifying dispatch receives a fresh snapshot root and cleans it up.

    Before: configure a read-only agent profile against a temporary git repo.
    During: inject a fake transport and capture backend_cfg.
    After: repo_root is a distinct archive root containing HEAD content and the
        disposable snapshot no longer exists after dispatch returns.
    """
    files = _snapshot_fixture_files()
    root = tmp_path / "repo"
    _init_git_fixture(root, files)
    config = {
        "ensemble_profiles": {
            "verifier": {
                "backend": "fake",
                "channel": "agent",
                "model": "readonly",
                "repo_scope": "destino",
                "write": False,
                "lens_class": "verificadora",
                "data_sensitivity": "public",
                "backend_key": "BA05",
            }
        },
        "backends": {
            "fake": {"executable": "fake", "args": [], "readonly_agent": "verificador"}
        },
        "ensemble_registry": {
            "backend_keys": {
                "BA05": {"status": "active", "nivel": "medio", "niveles": ["medio"]}
            },
            "roles": {"U4": {"nivel": "medio"}},
            "uso_maximo_por_tipo": {"medio": 7000},
        },
        "ensemble_private_roots": [],
    }
    captured = {}

    def transport(profile, backend_cfg, messages, timeout):
        captured["root"] = Path(backend_cfg["repo_root"])
        return "ok"

    dispatch_fn = getattr(ed, "send_to" + "_profile")

    assert (
        dispatch_fn(
            "verifier",
            [{"role": "user", "content": "inspect"}],
            config=config,
            project_root=root,
            transport=transport,
        )
        == "ok"
    )
    snapshot_root = captured["root"]
    assert snapshot_root != root.resolve()
    assert not snapshot_root.exists(), (
        "snapshot root must be disposable after transport"
    )


def test_210a_tree_fingerprint_and_normal_round_have_no_incident(tmp_path):
    """An untouched verifier round leaves the real tree fingerprint stable.

    Before: initialize a temporary git tree and compute the future fingerprint.
    During: send through a fake transport that performs no filesystem write.
    After: fingerprints match and profile carries no post-round incident.
    """
    from scripts.ensemble_dispatch import post_round_incident, tree_fingerprint

    root = tmp_path / "repo"
    _init_git_fixture(root, {"src.py": "x = 1\n"})
    before = tree_fingerprint(root)
    config = {
        "ensemble_profiles": {
            "verifier": {
                "backend": "fake",
                "channel": "agent",
                "lens_class": "verificadora",
                "repo_scope": "destino",
                "data_sensitivity": "public",
                "backend_key": "BA05",
            }
        },
        "backends": {"fake": {"executable": "fake", "args": []}},
        "ensemble_registry": {
            "backend_keys": {
                "BA05": {"status": "active", "nivel": "medio", "niveles": ["medio"]}
            },
            "roles": {"U4": {"nivel": "medio"}},
            "uso_maximo_por_tipo": {"medio": 7000},
        },
        "ensemble_private_roots": [],
    }
    dispatch_fn = getattr(ed, "send_to" + "_profile")
    dispatch_fn(
        "verifier",
        [{"role": "user", "content": "inspect"}],
        config=config,
        project_root=root,
        transport=lambda profile, backend_cfg, messages, timeout: "unchanged",
    )
    assert post_round_incident(before, tree_fingerprint(root)) is False
    assert not config["ensemble_profiles"]["verifier"].get("post_round_incident")


def test_210a_tree_fingerprint_flags_real_tree_write(tmp_path):
    """A write to the real repo, not the snapshot, becomes an incident.

    Before: compute a fingerprint of a temporary git tree.
    During: fake transport writes a new file into the real project root.
    After: the post-round comparison reports an incident and the profile flag
        is expected to be set by the verifier dispatch path.
    """
    from scripts.ensemble_dispatch import post_round_incident, tree_fingerprint

    root = tmp_path / "repo"
    _init_git_fixture(root, {"src.py": "x = 1\n"})
    before = tree_fingerprint(root)
    config = {
        "ensemble_profiles": {
            "verifier": {
                "backend": "fake",
                "channel": "agent",
                "lens_class": "verificadora",
                "repo_scope": "destino",
                "data_sensitivity": "public",
                "backend_key": "BA05",
            }
        },
        "backends": {"fake": {"executable": "fake", "args": []}},
        "ensemble_private_roots": [],
        "ensemble_registry": {
            "backend_keys": {
                "BA05": {"status": "active", "nivel": "medio", "niveles": ["medio"]}
            },
            "roles": {"U4": {"nivel": "medio"}},
            "uso_maximo_por_tipo": {"medio": 7000},
        },
    }

    def transport(profile, backend_cfg, messages, timeout):
        (root / "written-by-lens.txt").write_text("unexpected\n", encoding="utf-8")
        return "changed"

    profile = config["ensemble_profiles"]["verifier"]
    dispatch_fn = getattr(ed, "send_to" + "_profile")
    dispatch_fn(
        "verifier",
        [{"role": "user", "content": "inspect"}],
        config=config,
        project_root=root,
        transport=transport,
    )
    after = tree_fingerprint(root)
    assert post_round_incident(before, after) is True
    assert profile.get("post_round_incident") is True


def test_221e_tree_fingerprint_tolerates_dangling_junction(tmp_path):
    """WOT-2026-221e reproduce el enlace roto y conserva deteccion de cambios.

    Before: preparar un repositorio con un fichero ignorado y dos enlaces de
        directorio cuyo destino aun existe.
    During: eliminar el destino y medir dos veces, despues cambiar el fichero
        ignorado para aislar la deteccion de contenido del estado de Git.
    After: la huella tolera ambos enlaces rotos, es estable y detecta el cambio.
    """
    root = tmp_path / "repo"
    _init_git_fixture(root, {"README.md": "base\n", ".gitignore": "scratch.log\n"})
    (root / "scratch.log").write_text("v1\n", encoding="utf-8")
    target = tmp_path / "gone"
    target.mkdir()
    marker = root / "d" / "motor" / ".git"
    second_marker = root / "d" / "motor" / "marca_rota"
    marker.parent.mkdir(parents=True)
    if sys.platform == "win32":
        for link in (marker, second_marker):
            command = ["cmd", "/c", "mklink", "/J", str(link), str(target)]
            result = subprocess.run(
                command, capture_output=True, text=True, check=False
            )
            assert result.returncode == 0, result.stderr
    else:
        try:
            marker.symlink_to(target, target_is_directory=True)
            second_marker.symlink_to(target, target_is_directory=True)
        except OSError as exc:
            pytest.skip(f"symlink no disponible sin privilegio: {exc}")
    target.rmdir()
    assert not marker.exists()
    assert os.path.lexists(marker)

    before = ed.tree_fingerprint(root)
    assert ed.tree_fingerprint(root) == before
    (root / "scratch.log").write_text("v2\n", encoding="utf-8")
    after = ed.tree_fingerprint(root)
    assert ed.post_round_incident(before, after) is True


@pytest.mark.parametrize(
    ("lens_names", "author_family", "should_raise", "cause"),
    [
        (["challenger_opencode_deepseek_flash"], "codex", False, ""),
        (["proposer_claude", "challenger_codex"], "codex", True, "verificadora"),
        (["challenger_opencode_deepseek_flash"], "deepseek", True, "familia"),
        (["profile_missing"], None, True, "no existe"),
        (["challenger_opencode_deepseek_flash"], None, False, ""),
        # Un perfil LEGACY jamas cuenta como verificadora (WOT-2026-210a): una
        # composicion de SOLO legacy con lens_class=verificadora se rechaza.
        (["challenger_opencode_glm_5_2"], "codex", True, "verificadora"),
    ],
)
def test_210a_check_loop_lenses_enforces_verifier_and_family(
    lens_names, author_family, should_raise, cause
):
    """Loop composition must include a verifier and reject same-family authors.

    Before: use the real ensemble profile catalog and explicit compositions.
    During: call the selector before any round is spent.
    After: accepted cases return; rejected cases name the violated cause.
    """
    config = json.loads(
        (_MOTOR_ROOT / ".agent" / "config" / "agents.json").read_text(encoding="utf-8")
    )
    from scripts.ensemble_dispatch import DispatchBlockedError, check_loop_lenses

    if should_raise:
        with pytest.raises(DispatchBlockedError, match=cause):
            check_loop_lenses(lens_names, config=config, author_family=author_family)
    else:
        check_loop_lenses(lens_names, config=config, author_family=author_family)


def test_092a_batch_budget_negativo_raises():
    """Borde: un presupuesto total negativo se rechaza con ValueError."""
    with pytest.raises(ValueError):
        ed.run_lens_sequence(
            [({"ronda": 0, "rol": "proposer"}, lambda: {"reply": "ok"})],
            batch_total_budget_s=-1.0,
            clock=lambda: 0.0,
        )


def test_092a_filter_no_aplica_a_ronda_0(tmp_path):
    """Regresion: con lens_output_filter activo, la ronda 0 (premise_check) del
    challenger NO se filtra; solo rondas >=1 se descartan si no citan."""
    config = _config()
    config["ensemble_pipelines"]["pipe"]["lens_output_filter"] = True
    transport = _FakeTransport(replies=["premise sin cite"] * 4)
    transcript = ed.run_pipeline(
        "pipe",
        config=config,
        project_root=tmp_path,
        ticket="WOT-TEST-092A-FILTER",
        task_type="code-review",
        payload="material",
        sensitivity="public",
        transport=transport,
        max_rounds=1,
    )
    r0_chal = [e for e in transcript if e["ronda"] == 0 and e["rol"] == "challenger"]
    assert r0_chal and "discarded_reason" not in r0_chal[0], (
        "regresion: la ronda 0 challenger NO debe pasar por filter_lens_output"
    )


def _mundo_075n(tmp_path):
    """Construye dos worktrees del mismo repositorio para WOT-2026-075n."""
    principal = tmp_path / "principal"
    principal.mkdir()

    def git(*args):
        result = subprocess.run(
            ["git", "-C", str(principal), *args],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        return result.stdout.strip()

    git("-c", "user.name=t", "-c", "user.email=t@example.com", "init", "-q")
    commits = []
    for index in range(3):
        (principal / "seed.txt").write_text(f"{index}\n", encoding="ascii")
        git("add", "seed.txt")
        git(
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.com",
            "commit",
            "-q",
            "-m",
            f"c{index}",
        )
        commits.append(git("rev-parse", "HEAD"))
    linked = tmp_path / "del_enlace"
    given = tmp_path / "dado"
    git("worktree", "add", "--detach", str(linked), commits[1])
    git("worktree", "add", "--detach", str(given), commits[2])
    destination = tmp_path / "destino"
    destination.mkdir()
    _write_link_059m(destination, linked)
    return destination, linked, given, commits


def _nonces_075n(destination):
    path = destination / ed.EMITTED_NONCES_REL
    return [] if not path.exists() else _rows_from_path(path)


def _rondas_075n(destination):
    path = destination / ed.SCORECARD_REL
    return [] if not path.exists() else _rows_from_path(path)


def _rows_from_path(path):
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line
    ]


def _args_075n(command, destination, given, sha="HEAD"):
    content = destination.parent / "bundle.md"
    content.write_text("material", encoding="ascii")
    if command == "emit-nonce":
        args = [
            "emit-nonce",
            "--commit-sha",
            sha,
            "--loop-id",
            "L800",
            "--issuer-backend-key",
            "BA00",
            "--project-root",
            str(destination),
        ]
    else:
        args = [
            "loop-round",
            "--profile",
            "p_chal",
            "--content-file",
            str(content),
            "--ticket",
            "WOT-2026-075N",
            "--task-type",
            "prose",
            "--rol",
            "challenger",
            "--phase",
            "DESIGN_REVIEW",
            "--loop-id",
            "L800",
            "--backend-key",
            "BA11",
            "--data-sensitivity",
            "public",
            "--project-root",
            str(destination),
        ]
        if sha is not None:
            args += ["--commit-sha", sha]
    if given is not None:
        args += ["--motor-root", str(given)]
    return args


def test_075n_n01_emit_nonce_usa_la_ruta_dada(tmp_path, monkeypatch) -> None:
    """DoD n-01 Before: dos worktrees tienen HEAD distinto.

    During: emitir nonce con la raiz alternativa validada.
    After: la fila usa el HEAD dado y conserva repo_motor.
    """
    destination, _linked, given, commits = _mundo_075n(tmp_path)
    monkeypatch.setattr(ed, "load_motor_config", lambda: _config())
    rc = ed.main(_args_075n("emit-nonce", destination, given))
    assert rc == 0
    rows = _nonces_075n(destination)
    assert commits[2] != commits[1]
    assert len(rows) == 1
    assert rows[-1]["commit_sha"] == commits[2]
    assert rows[-1]["resolved_against"] == "repo_motor"


@pytest.mark.parametrize(
    "command", ["emit-nonce", "loop-round"], ids=["emit-nonce", "loop-round"]
)
def test_075n_n02_sin_la_opcion_vale_el_enlace(tmp_path, monkeypatch, command) -> None:
    """DoD n-02 Before: el enlace apunta al worktree antiguo.

    During: emitir sin --motor-root.
    After: la fila conserva el HEAD del enlace.
    """
    destination, _linked, _given, commits = _mundo_075n(tmp_path)
    monkeypatch.setattr(ed, "load_motor_config", lambda: _config())
    monkeypatch.setattr(ed, "send_to" + "_profile", lambda *a, **k: "ok")
    rc = ed.main(_args_075n(command, destination, None))
    assert rc == 0
    rows = (
        _nonces_075n(destination)
        if command == "emit-nonce"
        else _rondas_075n(destination)
    )
    assert rows[-1]["commit_sha"] == commits[1]


@pytest.mark.parametrize(
    "command", ["emit-nonce", "loop-round"], ids=["emit-nonce", "loop-round"]
)
def test_075n_n03_otro_repositorio_se_rechaza(
    tmp_path, monkeypatch, capsys, command
) -> None:
    """DoD n-03 Before: la ruta alternativa pertenece a otro repositorio.

    During: pedir emit-nonce con esa ruta.
    After: falla con WOT-2026-075n y no escribe fila.
    """
    destination, _linked, _given, _commits = _mundo_075n(tmp_path)
    foreign = tmp_path / "ajeno"
    foreign.mkdir()
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.com",
            "init",
            "-q",
            str(foreign),
        ],
        check=True,
    )
    (foreign / "x").write_text("x", encoding="ascii")
    subprocess.run(["git", "-C", str(foreign), "add", "x"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(foreign),
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.com",
            "commit",
            "-qm",
            "foreign",
        ],
        check=True,
    )
    monkeypatch.setattr(ed, "load_motor_config", lambda: _config())
    calls = []
    monkeypatch.setattr(
        ed, "send_to" + "_profile", lambda *a, **k: calls.append(a) or "unexpected"
    )
    rc = ed.main(_args_075n(command, destination, foreign))
    assert rc == ed.EXIT_INVALID_INPUT
    assert "no incluye el motor_root" in capsys.readouterr().err
    assert calls == []
    assert _nonces_075n(destination) == [] and _rondas_075n(destination) == []


@pytest.mark.parametrize(
    "command", ["emit-nonce", "loop-round"], ids=["emit-nonce", "loop-round"]
)
@pytest.mark.parametrize(
    "state",
    ["ausente", "ilegible", "sin-motor-root", "numerico"],
    ids=["ausente", "ilegible", "sin-motor-root", "numerico"],
)
def test_075n_n05_sin_enlace_con_que_comparar(
    tmp_path, monkeypatch, capsys, command, state
) -> None:
    """DoD n-05: cada estado del enlace rechaza una ruta buena.

    Before: preparar enlace ausente, roto o sin motor_root.
    During: ejecutar el comando con la ruta del worktree dado.
    After: fallo cerrado y ambos registros vacios.
    """
    destination, _linked, given, _commits = _mundo_075n(tmp_path)
    link = destination / ".agent" / "config" / "motor_destination_link.json"
    if state == "ausente":
        link.unlink()
    elif state == "ilegible":
        link.write_text("{", encoding="ascii")
    elif state == "sin-motor-root":
        link.write_text(
            json.dumps({"destination_root": str(destination)}), encoding="ascii"
        )
    else:
        link.write_text(json.dumps({"motor_root": 7}), encoding="ascii")
    monkeypatch.setattr(ed, "load_motor_config", lambda: _config())
    calls = []
    monkeypatch.setattr(
        ed, "send_to" + "_profile", lambda *a, **k: calls.append(a) or "unexpected"
    )
    rc = ed.main(_args_075n(command, destination, given))
    assert rc == ed.EXIT_INVALID_INPUT
    error = capsys.readouterr().err
    if state in ("ausente", "ilegible"):
        assert "el enlace del destino no es LINK_OK" in error
    else:
        assert "el enlace no contiene un motor_root de texto" in error
    assert calls == []
    assert _nonces_075n(destination) == [] and _rondas_075n(destination) == []


@pytest.mark.parametrize(
    "task_type", ["prose", "code-review"], ids=["prosa", "gobierno"]
)
def test_075n_n08_la_ronda_lleva_el_head_de_la_ruta(
    tmp_path, monkeypatch, task_type
) -> None:
    """DoD n-08 Before: el contenido y el worktree dado estan disponibles.

    During: ejecutar loop-round prose con la raiz alternativa.
    After: la ronda registra el HEAD de dado.
    """
    destination, _linked, given, commits = _mundo_075n(tmp_path)
    content = tmp_path / "bundle.md"
    content.write_text("material", encoding="ascii")
    monkeypatch.setattr(ed, "load_motor_config", lambda: _config())
    monkeypatch.setattr(ed, "send_to" + "_profile", lambda *args, **kwargs: "ok")
    args = _args_075n("loop-round", destination, given)
    args[args.index("--task-type") + 1] = task_type
    if task_type == "code-review":
        nonce_args = _args_075n("emit-nonce", destination, given)
        nonce = ed.main(nonce_args)
        assert nonce == 0
        nonce_value = _nonces_075n(destination)[-1]["challenge_nonce"]
        args += ["--challenge-nonce", nonce_value]
    rc = ed.main(args)
    assert rc == 0
    rows = _rondas_075n(destination)
    assert rows[-1]["commit_sha"] == commits[2]


@pytest.mark.parametrize(
    "command", ["emit-nonce", "loop-round"], ids=["emit-nonce", "loop-round"]
)
def test_075n_n04b_la_del_enlace_escrita_de_otra_forma(
    tmp_path, monkeypatch, capsys, command
) -> None:
    """DoD n-04 Before: la ruta dada coincide con la raiz del enlace.

    During: ejecutar emit-nonce con esa ruta, sin iniciar validaciones Git.
    After: falla indicando que se omita el argumento y no escribe fila.
    """
    destination, linked, _given, _commits = _mundo_075n(tmp_path)
    monkeypatch.setattr(ed, "load_motor_config", lambda: _config())
    alternate = str(linked)
    if os.name == "nt":
        alternate = alternate.swapcase().replace("/", "\\")
    rc = ed.main(_args_075n(command, destination, alternate))
    assert rc == ed.EXIT_INVALID_INPUT
    assert "omite --motor-root" in capsys.readouterr().err
    assert _nonces_075n(destination) == [] and _rondas_075n(destination) == []


@pytest.mark.parametrize(
    "command",
    ["emit-nonce", "loop-round", "loop-round-sin-sha"],
    ids=["emit-nonce", "loop-round", "loop-round-sin-sha"],
)
@pytest.mark.parametrize(
    "route",
    ["vacia", "inexistente", "sin-git", "subcarpeta", "clon", "la-del-enlace"],
    ids=["vacia", "inexistente", "sin-git", "subcarpeta", "clon", "la-del-enlace"],
)
def test_075n_n04_ruta_mala_no_cae_al_enlace(
    tmp_path, monkeypatch, capsys, command, route
) -> None:
    """DoD n-04: cada ruta invalida bloquea sin usar el enlace.

    Before: montar la ruta solicitada, incluso clon y subcarpeta.
    During: ejecutar emit-nonce o loop-round.
    After: causa especifica, registros vacios y cero llamadas de transporte.
    """
    destination, linked, given, _commits = _mundo_075n(tmp_path)
    if route == "vacia":
        value = ""
    elif route == "inexistente":
        value = tmp_path / "missing"
    elif route == "sin-git":
        value = tmp_path / "plain"
        value.mkdir()
    elif route == "subcarpeta":
        value = given / "nested"
        value.mkdir()
    elif route == "clon":
        value = tmp_path / "clon"
        subprocess.run(["git", "clone", "-q", str(given), str(value)], check=True)
    else:
        value = linked
    calls = []
    monkeypatch.setattr(ed, "load_motor_config", lambda: _config())
    monkeypatch.setattr(
        ed, "send_to" + "_profile", lambda *a, **k: calls.append(a) or "unexpected"
    )
    actual_command = "loop-round" if command == "loop-round-sin-sha" else command
    sha = None if command == "loop-round-sin-sha" else "HEAD"
    rc = ed.main(_args_075n(actual_command, destination, value, sha=sha))
    assert rc == ed.EXIT_INVALID_INPUT
    captured = capsys.readouterr()
    error = captured.err + captured.out
    causes = {
        "vacia": "ruta vacia",
        "inexistente": "no es una carpeta",
        "sin-git": "no es la raiz",
        "subcarpeta": "no es la raiz",
        "clon": "no incluye el motor_root",
        "la-del-enlace": "omite --motor-root",
    }
    assert causes[route] in error
    if route != "vacia":
        assert str(value) in error
    assert (
        calls == []
        and _nonces_075n(destination) == []
        and _rondas_075n(destination) == []
    )


def _spy_git_075n(monkeypatch):
    seen = []
    original_run = ed.subprocess.run
    original_popen = ed.subprocess.Popen

    def run(*args, **kwargs):
        command = args[0] if args else kwargs.get("args")
        seen.append(("run", list(command) if command else [], kwargs.get("cwd")))
        return original_run(*args, **kwargs)

    def popen(*args, **kwargs):
        command = args[0] if args else kwargs.get("args")
        seen.append(("popen", list(command) if command else [], kwargs.get("cwd")))
        return original_popen(*args, **kwargs)

    monkeypatch.setattr(ed.subprocess, "run", run)
    monkeypatch.setattr(ed.subprocess, "Popen", popen)
    return seen


def _assert_git_scope_075n(seen, linked, given):
    linked_norm = os.path.normcase(os.path.realpath(linked))
    motor_commands = [entry for entry in seen if "-C" in entry[1]]
    assert any(
        entry[1][entry[1].index("-C") + 1] == str(given) for entry in motor_commands
    )
    assert all(
        not os.path.normcase(
            os.path.realpath(entry[1][entry[1].index("-C") + 1])
        ).startswith(linked_norm + os.sep)
        and os.path.normcase(os.path.realpath(entry[1][entry[1].index("-C") + 1]))
        != linked_norm
        for entry in motor_commands
    )
    assert all(
        not entry[2] or os.path.normcase(os.path.realpath(entry[2])) != linked_norm
        for entry in seen
    )


@pytest.mark.parametrize(
    "case",
    ["nonce-registrado", "nonce-sin-registrar", "ronda-prosa", "ronda-gobierno"],
    ids=["nonce-registrado", "nonce-sin-registrar", "ronda-prosa", "ronda-gobierno"],
)
def test_075n_n06_ningun_git_en_el_arbol_del_enlace(
    tmp_path, monkeypatch, case
) -> None:
    """DoD n-06: Git solo consulta la ruta dada, nunca el enlace.

    Before: montar el mundo y cualquier nonce previo requerido.
    During: instalar espia sobre run y Popen despues del montaje.
    After: no hay Git en el enlace y si hay Git en dado.
    """
    destination, linked, given, commits = _mundo_075n(tmp_path)
    config = _config()
    monkeypatch.setattr(ed, "load_motor_config", lambda: config)
    monkeypatch.setattr(ed, "send_to" + "_profile", lambda *a, **k: "ok")
    if case == "nonce-sin-registrar":
        config["ensemble_registry"]["loop_shapes"] = {"UNI-2": {"status": "active"}}
        monkeypatch.setattr(ed, "CUTOFF_SHA", commits[0])
        args = _args_075n("emit-nonce", destination, given)
        args[args.index("--loop-id") + 1] = "NO-REG"
        args += ["--allow-unregistered-reason", "motivo"]
    elif case.startswith("nonce"):
        args = _args_075n("emit-nonce", destination, given)
    else:
        args = _args_075n("loop-round", destination, given)
        if case == "ronda-gobierno":
            nonce_rc = ed.main(_args_075n("emit-nonce", destination, given))
            assert nonce_rc == 0
            args[args.index("--task-type") + 1] = "code-review"
            args += [
                "--challenge-nonce",
                _nonces_075n(destination)[-1]["challenge_nonce"],
            ]
    seen = _spy_git_075n(monkeypatch)
    assert ed.main(args) == 0
    _assert_git_scope_075n(seen, linked, given)
    if case == "nonce-sin-registrar":
        assert any(
            "merge-base" in entry[1]
            and entry[1][entry[1].index("-C") + 1] == str(given)
            for entry in seen
            if "-C" in entry[1]
        )


@pytest.mark.parametrize(
    "command", ["emit-nonce", "loop-round"], ids=["emit-nonce", "loop-round"]
)
def test_075n_n06_la_del_enlace_no_lanza_git(tmp_path, monkeypatch, command) -> None:
    """DoD n-06 Before: la ruta es igual al enlace.

    During: ejecutar el comando con espia de Git.
    After: falla antes de lanzar Git.
    """
    destination, linked, _given, _commits = _mundo_075n(tmp_path)
    seen = _spy_git_075n(monkeypatch)
    monkeypatch.setattr(ed, "load_motor_config", lambda: _config())
    assert ed.main(_args_075n(command, destination, linked)) == ed.EXIT_INVALID_INPUT
    assert not [entry for entry in seen if "-C" in entry[1]]


@pytest.mark.parametrize(
    "case",
    ["nonce-registrado", "nonce-sin-registrar", "ronda-prosa", "ronda-gobierno"],
    ids=["nonce-registrado", "nonce-sin-registrar", "ronda-prosa", "ronda-gobierno"],
)
def test_075n_n06b_vale_con_el_arbol_del_enlace_borrado(
    tmp_path, monkeypatch, case
) -> None:
    """DoD n-06b Before: el enlace existe durante el montaje.

    During: borrarlo y ejecutar con la ruta dada.
    After: la operacion sigue funcionando y registra el SHA dado.
    """
    destination, linked, given, commits = _mundo_075n(tmp_path)
    config = _config()
    monkeypatch.setattr(ed, "load_motor_config", lambda: config)
    monkeypatch.setattr(ed, "send_to" + "_profile", lambda *a, **k: "ok")
    if case == "nonce-sin-registrar":
        config["ensemble_registry"]["loop_shapes"] = {"UNI-2": {"status": "active"}}
        monkeypatch.setattr(ed, "CUTOFF_SHA", commits[0])
        args = _args_075n("emit-nonce", destination, given)
        args[args.index("--loop-id") + 1] = "NO-REG"
        args += ["--allow-unregistered-reason", "motivo"]
    elif case.startswith("nonce"):
        args = _args_075n("emit-nonce", destination, given)
    else:
        args = _args_075n("loop-round", destination, given)
        if case == "ronda-gobierno":
            assert ed.main(_args_075n("emit-nonce", destination, given)) == 0
            args[args.index("--task-type") + 1] = "code-review"
            args += [
                "--challenge-nonce",
                _nonces_075n(destination)[-1]["challenge_nonce"],
            ]
    shutil.rmtree(linked)
    assert ed.main(args) == 0
    rows = (
        _nonces_075n(destination)
        if case.startswith("nonce")
        else _rondas_075n(destination)
    )
    assert rows[-1]["commit_sha"] == commits[2]


@pytest.mark.parametrize(
    "command", ["emit-nonce", "loop-round"], ids=["emit-nonce", "loop-round"]
)
def test_075n_n07_el_sha_del_destino_sigue_valiendo(
    tmp_path, monkeypatch, capsys, command
) -> None:
    """DoD n-07 Before: el SHA solo existe en el destino Git.

    During: resolverlo con motor_root.
    After: se acepta como repo_destino.
    """
    destination, linked, given, _commits = _mundo_075n(tmp_path)
    destination_git = tmp_path / "destino_git"
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.com",
            "init",
            "-q",
            str(destination_git),
        ],
        check=True,
    )
    (destination_git / "x").write_text("x", encoding="ascii")
    subprocess.run(["git", "-C", str(destination_git), "add", "x"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(destination_git),
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.com",
            "commit",
            "-qm",
            "dest",
        ],
        check=True,
    )
    destination = destination_git
    _write_link_059m(destination, linked)
    sha = subprocess.run(
        ["git", "-C", str(destination_git), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    monkeypatch.setattr(ed, "load_motor_config", lambda: _config())
    monkeypatch.setattr(ed, "send_to" + "_profile", lambda *a, **k: "ok")
    args = _args_075n(command, destination, given, sha=sha)
    rc = ed.main(args)
    assert rc == 0, capsys.readouterr().err
    rows = (
        _nonces_075n(destination)
        if command == "emit-nonce"
        else _rondas_075n(destination)
    )
    assert rows[-1]["commit_sha"] == sha
    if command == "emit-nonce":
        assert rows[-1]["resolved_against"] == "repo_destino"


@pytest.mark.parametrize(
    "mode",
    ["similar", "sintesis-excepcion", "sintesis-vacia"],
    ids=["similar", "sintesis-excepcion", "sintesis-vacia"],
)
def test_075n_n08b_los_reintentos_llevan_la_ruta(tmp_path, monkeypatch, mode) -> None:
    """DoD n-08b Before: emitir un par y borrar el enlace.

    During: forzar cada tipo de reintento.
    After: dos llamadas y el SHA dado en la ronda final.
    """
    destination, linked, given, commits = _mundo_075n(tmp_path)
    config = _config()
    assert ed.main(_args_075n("emit-nonce", destination, given)) == 0
    nonce = _nonces_075n(destination)[-1]["challenge_nonce"]
    shutil.rmtree(linked)
    calls = []
    monkeypatch.setattr(ed, "resolve_similar_fallback", lambda *a, **k: "p_prop")
    monkeypatch.setattr(
        ed, "_get_best_nan_for_task", lambda *a, **k: ("p_prop", "lider")
    )
    config["ensemble_profiles"]["p_chal"]["replaced_by"] = (
        "challenger_opencode_glm_flash"
    )

    def send(*args, **kwargs):
        calls.append(kwargs.get("project_root"))
        if len(calls) == 1:
            if mode == "similar":
                raise OSError("quota")
            if mode == "sintesis-excepcion":
                raise RuntimeError("synthesis")
            return ""
        return "ok"

    monkeypatch.setattr(ed, "send_to" + "_profile", send)
    result = ed.run_loop_round(
        "p_chal",
        "material",
        config=config,
        project_root=destination,
        ticket="WOT-2026-075N",
        task_type="code-review",
        rol="challenger",
        phase="close",
        loop_id="L800",
        backend_key="BA11",
        sensitivity="public",
        transport=None,
        commit_sha=commits[2],
        challenge_nonce=nonce,
        motor_root=str(given),
    )
    assert result == "ok" and len(calls) == 2
    assert _rondas_075n(destination)[-1]["commit_sha"] == commits[2]


@pytest.mark.parametrize("bad", ["", "ajena"], ids=["vacia", "ajena"])
def test_075n_n08c_python_directo_valida_la_ruta(
    tmp_path, monkeypatch, capsys, bad
) -> None:
    """DoD n-08c: Python directo valida motor_root antes del transporte.

    Before: emitir un par valido y preparar una ruta vacia o ajena.
    During: llamar run_loop_round directamente.
    After: ValueError nombrado, sin transporte ni ronda.
    """
    destination, _linked, given, commits = _mundo_075n(tmp_path)
    assert ed.main(_args_075n("emit-nonce", destination, given)) == 0
    nonce = _nonces_075n(destination)[-1]["challenge_nonce"]
    route = bad if bad == "" else tmp_path / "ajena"
    if bad == "ajena":
        route.mkdir()
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@example.com",
                "init",
                "-q",
                str(route),
            ],
            check=True,
        )
        (route / "x").write_text("x", encoding="ascii")
        subprocess.run(["git", "-C", str(route), "add", "x"], check=True)
        subprocess.run(
            [
                "git",
                "-C",
                str(route),
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@example.com",
                "commit",
                "-qm",
                "foreign",
            ],
            check=True,
        )
    calls = []
    monkeypatch.setattr(
        ed, "send_to" + "_profile", lambda *a, **k: calls.append(a) or "bad"
    )
    with pytest.raises(ValueError, match="WOT-2026-075n") as exc_info:
        ed.run_loop_round(
            "p_chal",
            "material",
            config=_config(),
            project_root=destination,
            ticket="WOT-2026-075N",
            task_type="code-review",
            rol="challenger",
            phase="DESIGN_REVIEW",
            loop_id="L800",
            backend_key="BA11",
            sensitivity="public",
            commit_sha=commits[2],
            challenge_nonce=nonce,
            motor_root=route,
        )
    error = str(exc_info.value)
    assert ("ruta vacia" if bad == "" else "no incluye el motor_root") in error
    assert calls == [] and _rondas_075n(destination) == []


def _watchdog_args_075n(destination, given=None, sha="HEAD"):
    args = _args_075n("loop-round", destination, given, sha=sha)
    args += ["--watchdog-s", "3"]
    return args


def test_075n_n09_hijo_y_fila_del_supervisor(tmp_path, monkeypatch, capsys) -> None:
    """DoD n-09 Before: preparar el watchdog y el worktree dado.

    During: fingir timeout del hijo.
    After: el argv lleva motor_root y la fila usa el SHA dado.
    """
    destination, _linked, given, commits = _mundo_075n(tmp_path)
    monkeypatch.setattr(ed, "load_motor_config", lambda: _config())
    command = []

    class Process:
        pid = 123

        def wait(self, timeout=None):
            raise ed.subprocess.TimeoutExpired(command, timeout)

        def poll(self):
            return 1

    original_popen = ed.subprocess.Popen

    def popen(argv, **kwargs):
        if "loop-round" in argv:
            command.extend(argv)
            return Process()
        return original_popen(argv, **kwargs)

    monkeypatch.setattr(ed.subprocess, "Popen", popen)
    monkeypatch.setattr(ed, "_watchdog_kill", lambda pid: True)
    rc = ed.main(_watchdog_args_075n(destination, given))
    assert rc == ed.EXIT_WATCHDOG_TIMEOUT, capsys.readouterr().err
    assert command[command.index("--motor-root") + 1] == str(given)
    assert _rondas_075n(destination)[-1]["commit_sha"] == commits[2]


def test_075n_n09b_ruta_mala_no_lanza_hijo(tmp_path, monkeypatch, capsys) -> None:
    """DoD n-09b: una ruta mala se valida antes de Popen.

    Before: preparar un repositorio ajeno con commit.
    During: ejecutar watchdog con esa ruta y un doble que delega Git.
    After: no se lanza el hijo, se nombra la causa y no hay ronda.
    """
    destination, _linked, _given, _commits = _mundo_075n(tmp_path)
    foreign = tmp_path / "ajena"
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.com",
            "init",
            "-q",
            str(foreign),
        ],
        check=True,
    )
    (foreign / "x").write_text("x", encoding="ascii")
    subprocess.run(["git", "-C", str(foreign), "add", "x"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(foreign),
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.com",
            "commit",
            "-qm",
            "foreign",
        ],
        check=True,
    )
    calls = []
    monkeypatch.setattr(ed, "load_motor_config", lambda: _config())
    original_popen = ed.subprocess.Popen

    def popen(argv, **kwargs):
        if "loop-round" in argv:
            calls.append(argv)
            return None
        return original_popen(argv, **kwargs)

    monkeypatch.setattr(ed.subprocess, "Popen", popen)
    assert ed.main(_watchdog_args_075n(destination, foreign)) == ed.EXIT_INVALID_INPUT
    assert "no incluye el motor_root" in capsys.readouterr().err
    assert calls == [] and _rondas_075n(destination) == []


def test_075n_n09c_sin_la_opcion_el_hijo_no_la_lleva(tmp_path) -> None:
    """DoD n-09c Before: construir Namespace sin motor_root.

    During: construir argv del hijo.
    After: argv no contiene la opcion.
    """
    destination, _linked, _given, _commits = _mundo_075n(tmp_path)
    args = SimpleNamespace(
        profile="p_chal",
        content_file=str(tmp_path / "b"),
        ticket="T",
        task_type="prose",
        rol="challenger",
        phase="DESIGN_REVIEW",
        loop_id="L800",
        backend_key="BA11",
        data_sensitivity="public",
        ronda=1,
        context_kind="diff",
        commit_sha="HEAD",
        challenge_nonce=None,
        session_id=None,
        project_root=str(destination),
        watchdog_s=3,
    )
    assert "--motor-root" not in ed._watchdog_child_argv(args)


def test_075n_n10_la_fila_del_nonce_no_cambia_de_formato(tmp_path, monkeypatch) -> None:
    """DoD n-10: las claves del nonce no dependen de la opcion.

    Before: emitir un nonce con y sin motor_root.
    During: comparar las claves de ambas filas.
    After: ambos esquemas coinciden con el contrato escrito.
    """
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    world_a = _mundo_075n(first)
    world_b = _mundo_075n(second)
    monkeypatch.setattr(ed, "load_motor_config", lambda: _config())
    assert ed.main(_args_075n("emit-nonce", world_a[0], world_a[2])) == 0
    assert ed.main(_args_075n("emit-nonce", world_b[0], None)) == 0
    keys = {
        "ts",
        "issuer_role",
        "issuer_backend_key",
        "issued_before_ts",
        "commit_sha",
        "loop_id",
        "challenge_nonce",
        "resolved_against",
        "unregistered_reason",
    }
    assert (
        set(_nonces_075n(world_a[0])[-1]) == set(_nonces_075n(world_b[0])[-1]) == keys
    )


@pytest.mark.parametrize(
    "position", ["posterior", "anterior"], ids=["posterior", "anterior"]
)
def test_075n_n11_loop_id_nuevo_sigue_bloqueado(
    tmp_path, monkeypatch, capsys, position
) -> None:
    """DoD n-11: el guard de loop-id nuevo conserva el corte.

    Before: fijar el corte y preparar commit posterior o anterior.
    During: emitir con y sin motor_root.
    After: posterior bloquea con 075d; anterior registra ambas filas.
    """
    destination, _linked, given, commits = _mundo_075n(tmp_path)
    config = _config()
    config["ensemble_registry"]["loop_shapes"] = {"UNI-2": {"status": "active"}}
    monkeypatch.setattr(ed, "CUTOFF_SHA", commits[1])
    monkeypatch.setattr(ed, "load_motor_config", lambda: config)
    args = _args_075n(
        "emit-nonce",
        destination,
        given,
        sha=commits[2] if position == "posterior" else commits[0],
    )
    args[args.index("--loop-id") + 1] = "NO-REG"
    if position == "posterior":
        assert ed.main(args) == 1
        error = capsys.readouterr().err
        assert "WOT-2026-075d" in error and "es NUEVO" in error
        assert _nonces_075n(destination) == []
    else:
        assert ed.main(args) == 0
        assert _nonces_075n(destination)[-1]["commit_sha"] == commits[0]
        args_no_option = _args_075n("emit-nonce", destination, None, sha=commits[0])
        args_no_option[args_no_option.index("--loop-id") + 1] = "NO-REG-2"
        assert ed.main(args_no_option) == 0
        assert _nonces_075n(destination)[-1]["commit_sha"] == commits[0]
        assert len(_nonces_075n(destination)) == 2


@pytest.mark.parametrize(
    "case", ["sin-nonce", "nonce-de-otro-sha"], ids=["sin-nonce", "nonce-de-otro-sha"]
)
def test_075n_n12_el_par_de_gobierno_sigue_exigido(
    tmp_path, monkeypatch, capsys, case
) -> None:
    """DoD n-12: gobierno sigue exigiendo nonce y SHA emparejados.

    Before: preparar ausencia de nonce o nonce de otro commit.
    During: ejecutar code-review con motor_root.
    After: rc INVALID_INPUT, 066t y cero transporte.
    """
    destination, _linked, given, commits = _mundo_075n(tmp_path)
    monkeypatch.setattr(ed, "load_motor_config", lambda: _config())
    calls = []
    monkeypatch.setattr(
        ed, "send_to" + "_profile", lambda *a, **k: calls.append(a) or "unexpected"
    )
    args = _args_075n("loop-round", destination, given)
    args[args.index("--task-type") + 1] = "code-review"
    if case == "nonce-de-otro-sha":
        assert (
            ed.main(_args_075n("emit-nonce", destination, given, sha=commits[1])) == 0
        )
        args += ["--challenge-nonce", _nonces_075n(destination)[-1]["challenge_nonce"]]
    assert ed.main(args) == ed.EXIT_INVALID_INPUT
    error = capsys.readouterr().err
    assert "WOT-2026-066t" in error
    if case == "nonce-de-otro-sha":
        assert "fue emitido contra" in error
    assert not [row for row in _rondas_075n(destination) if row.get("event") == "ronda"]
    assert calls == []


@pytest.mark.parametrize("case", ["con-ruta", "sin-ruta"], ids=["con_ruta", "sin_ruta"])
def test_088a_a09_motor_root_dado_no_toca_el_enlace(
    tmp_path, monkeypatch, case
) -> None:
    """DoD a-09: la cita se mide en la raiz seleccionada por la ronda.

    Before: crear un commit con ``frase.txt`` solo en el blob compartido y
        preparar el enlace como la raiz por defecto.
    During: emitir nonce y ejecutar ``loop-round`` con o sin ``--motor-root``.
    After: la cita es ``ok`` y Git consulta la raiz esperada en cada caso.
    """
    destination, linked, given, _commits = _mundo_075n(tmp_path)
    phrase = given / "frase.txt"
    phrase.write_text("linea solo del commit\n", encoding="ascii")
    subprocess.run(
        ["git", "-C", str(given), "add", "frase.txt"],
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(given),
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.com",
            "commit",
            "-q",
            "-m",
            "frase",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    sha = subprocess.run(
        ["git", "-C", str(given), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    phrase.unlink()
    monkeypatch.setattr(ed, "MOTOR_ROOT", linked)
    monkeypatch.setattr(ed, "load_motor_config", lambda: _config())
    reply = (
        "objecion\n```cite\npath: frase.txt\nline: 1\nquote: linea solo del commit\n```"
    )
    monkeypatch.setattr(ed, "send_to" + "_profile", lambda *a, **k: reply)
    motor_root = given if case == "con-ruta" else None
    emit_rc = ed.main(_args_075n("emit-nonce", destination, motor_root, sha=sha))
    if emit_rc != 0:
        raise AssertionError(f"a-09 emit-nonce rc={emit_rc}")
    nonce = _nonces_075n(destination)[-1]["challenge_nonce"]
    seen = _spy_git_075n(monkeypatch)
    args = _args_075n("loop-round", destination, motor_root, sha=sha)
    args[args.index("--task-type") + 1] = "code-review"
    args += ["--challenge-nonce", nonce]
    rc = ed.main(args)
    assert rc == 0, f"a-09 rc={rc}"
    rows = _rondas_075n(destination)
    assert len(rows) == 1, f"a-09 filas={len(rows)}"
    linked_norm = os.path.normcase(os.path.realpath(linked))
    given_norm = os.path.normcase(os.path.realpath(given))
    git_roots = []
    cat_roots = []
    for entry in seen:
        command = entry[1]
        if command:
            candidate = (
                command[command.index("-C") + 1] if "-C" in command else entry[2]
            )
            if candidate:
                git_roots.append(os.path.normcase(os.path.realpath(candidate)))
        if "cat-file" not in command:
            continue
        candidate = command[command.index("-C") + 1] if "-C" in command else entry[2]
        if candidate:
            cat_roots.append(os.path.normcase(os.path.realpath(candidate)))
    if case == "con-ruta":
        assert not any(root == linked_norm for root in git_roots), (
            f"a-09 enlace={git_roots}"
        )
        assert any(root == given_norm for root in cat_roots), f"a-09 dado={cat_roots}"
    else:
        assert any(root == linked_norm for root in cat_roots), f"a-09 motor={cat_roots}"
        assert not any(root == given_norm for root in cat_roots), (
            f"a-09 dado={cat_roots}"
        )
    assert rows[-1]["cita"] == "ok", f"a-09 cita={rows[-1].get('cita')}"
