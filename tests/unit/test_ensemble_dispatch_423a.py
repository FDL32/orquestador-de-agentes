from __future__ import annotations

import json
import shutil
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest


sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import ensemble_dispatch as ed
from scripts.flight import autorizacion_fuera_vuelo as aff

from tests.unit.test_autorizacion_fuera_vuelo import _build_store, _insert_message
from tests.unit.test_ensemble_dispatch_levels import (
    CHAIN_ANCHOR_ID,
    CHAIN_MESSAGE_ID,
    _authorized_level_environment,
    _config,
)


MODEL = "gpt-6.2-sol"
OTHER_MODEL = "gpt-6.1-sol"


@pytest.fixture(autouse=True)
def _isolated_environment(monkeypatch, tmp_path) -> None:
    """Aisla el entorno de vuelo y el store global de cada prueba."""
    monkeypatch.delenv("FLIGHT_DIR", raising=False)
    monkeypatch.delenv("FLIGHT_OPS_DIR", raising=False)
    monkeypatch.setenv("T3_STATE_DB", str(tmp_path / "no-hay-store.sqlite"))


@pytest.fixture
def query_spy(monkeypatch):
    """Cuenta consultas fuera de vuelo y delega en la implementacion real."""
    calls = []
    original = aff.consultar_autorizacion_fuera_vuelo

    def spy(**kwargs):
        calls.append(kwargs)
        return original(**kwargs)

    monkeypatch.setattr(aff, "consultar_autorizacion_fuera_vuelo", spy)
    return calls


def _sol_config(access: str = "cuenta_propia") -> dict:
    """Construye el registro minimo del perfil sol."""
    return {
        "backends": {"codex": {}},
        "ensemble_profiles": {
            "p_sol": {
                "backend": "codex",
                "model": MODEL,
                "backend_key": "BA_SOL",
                "channel": "api",
            }
        },
        "ensemble_registry": {
            "backend_keys": {
                "BA_SOL": {
                    "status": "active",
                    "model": MODEL,
                    "nivel": "premium",
                    "niveles": ["premium"],
                    "acceso": access,
                }
            },
            "roles": {"U4": {"nivel": "medio"}, "U8": {"nivel": "alto"}},
            "uso_maximo_por_tipo": {
                "base": 1,
                "medio": 2,
                "alto": 3,
                "premium": 4,
            },
        },
    }


def _timestamp(hours: int = 0, minutes: int = 1) -> str:
    """Forma un timestamp UTC reciente para el mensaje fixture."""
    value = datetime.now(timezone.utc) - timedelta(hours=hours, minutes=minutes)
    return value.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _make_authorization(
    tmp_path: Path,
    destination: Path,
    *,
    backend: str = "codex",
    model: str = MODEL,
    age_hours: int = 0,
) -> tuple[Path, str, Path]:
    """Crea un mensaje temporal y emite su registro fuera de vuelo."""
    destination.mkdir(parents=True, exist_ok=True)
    store_dir = tmp_path / f"store-{uuid.uuid4().hex}"
    store_dir.mkdir()
    store = _build_store(store_dir)
    message_id = str(uuid.uuid4())
    literal = f"AUTORIZO {backend}/{model} por 2h"
    _insert_message(
        store,
        message_id=message_id,
        created_at=_timestamp(hours=age_hours),
        text=literal,
    )
    path = aff.emitir_autorizacion_fuera_vuelo(
        destino=destination,
        message_id=message_id,
        backend=backend,
        modelo=model,
        horas=2,
        store_path=store,
    )
    return store, message_id, path


def _gate_kwargs(destination: Path, store: Path, message_id: str) -> dict:
    """Construye los argumentos compartidos del gate."""
    return {
        "config": _sol_config(),
        "phase": "MANAGER_REVIEW",
        "project_root": destination,
        "peticion_usuario": message_id,
        "peticion_store_path": store,
        "peticion_anchor": None,
    }


def _assert_level_rejection(
    destination: Path,
    store: Path,
    message_id: str,
    config: dict | None = None,
    anchor: str | None = None,
) -> None:
    """Comprueba el rechazo canonico de una peticion de nivel superior."""
    config = _sol_config() if config is None else config
    kwargs = _gate_kwargs(destination, store, message_id)
    kwargs["config"] = config
    kwargs["peticion_anchor"] = anchor
    with pytest.raises(ed.LevelGateError) as excinfo:
        ed.evaluate_level_gate("p_sol", **kwargs)
    assert excinfo.value.reason == "nivel-no-autorizado"
    assert excinfo.value.detail == "premium>medio"


@pytest.mark.parametrize(
    "flight_dir", [None, "", "   "], ids=["absent", "empty", "spaces"]
)
def test_d01_valid_record_allows_premium_without_flight(
    flight_dir, monkeypatch, tmp_path, query_spy
) -> None:
    """Before: no hay vuelo utilizable; During: consulta un registro valido; After: permite premium."""
    if flight_dir is not None:
        monkeypatch.setenv("FLIGHT_DIR", flight_dir)
    destination = tmp_path / "destino"
    store, message_id, _ = _make_authorization(tmp_path, destination)

    result = ed.evaluate_level_gate(
        "p_sol", **_gate_kwargs(destination, store, message_id)
    )

    assert result["nivel_clave"] == "premium"
    assert result["nivel_max_uso"] == "medio"
    assert len(query_spy) == 1


def test_d01_scope_uses_key_model_and_profile_backend(
    monkeypatch, tmp_path, query_spy
) -> None:
    """Before: el perfil tiene un alias; During: usa backend y model de la clave; After: permite."""
    destination = tmp_path / "destino"
    store, message_id, _ = _make_authorization(tmp_path, destination)
    config = _sol_config()
    config["ensemble_profiles"]["p_sol"]["model"] = "alias-del-perfil"
    kwargs = _gate_kwargs(destination, store, message_id)
    kwargs["config"] = config

    result = ed.evaluate_level_gate("p_sol", **kwargs)

    assert result["nivel_clave"] == "premium"
    assert len(query_spy) == 1
    assert query_spy[0]["backend"] == "codex"
    assert query_spy[0]["modelo"] == MODEL


@pytest.mark.parametrize(
    "case",
    [
        "absent",
        "expired",
        "other_model",
        "other_backend",
        "other_destination",
        "missing_store",
    ],
)
def test_d02_rejects_without_valid_record(case, tmp_path, query_spy) -> None:
    """Before: falta una barrera del registro; During: consulta el gate; After: rechaza el nivel."""
    destination = tmp_path / "destino"
    destination.mkdir()
    if case == "absent":
        store_dir = tmp_path / "store-absent"
        store_dir.mkdir()
        store = _build_store(store_dir)
        message_id = str(uuid.uuid4())
    elif case == "expired":
        store, message_id, _ = _make_authorization(tmp_path, destination, age_hours=5)
    elif case == "other_model":
        store, message_id, _ = _make_authorization(
            tmp_path, destination, model=OTHER_MODEL
        )
    elif case == "other_backend":
        store, message_id, _ = _make_authorization(
            tmp_path, destination, backend="claude"
        )
    elif case == "other_destination":
        other = tmp_path / "otro-destino"
        store, message_id, source = _make_authorization(tmp_path, other)
        target = destination / ".agent" / "runtime" / "authorizations"
        target.mkdir(parents=True)
        shutil.copyfile(source, target / source.name)
    else:
        store, message_id, _ = _make_authorization(tmp_path, destination)
        store = tmp_path / "missing.sqlite"

    _assert_level_rejection(destination, store, message_id)
    assert len(query_spy) == 1


@pytest.mark.parametrize(
    "case",
    ["key_missing", "key_empty", "backend_missing", "backend_empty"],
)
def test_d02_incomplete_scope_rejects_before_query(
    case, tmp_path, monkeypatch, query_spy
) -> None:
    """Before: falta backend o model; During: valida el ambito primero; After: rechaza sin consulta."""
    destination = tmp_path / "destino"
    store, message_id, _ = _make_authorization(tmp_path, destination)
    config = _sol_config()
    if case == "key_missing":
        config["ensemble_registry"]["backend_keys"]["BA_SOL"].pop("model")
    elif case == "key_empty":
        config["ensemble_registry"]["backend_keys"]["BA_SOL"]["model"] = ""
    elif case == "backend_missing":
        config["ensemble_profiles"]["p_sol"].pop("backend")
    else:
        config["ensemble_profiles"]["p_sol"]["backend"] = ""

    _assert_level_rejection(destination, store, message_id, config)
    assert len(query_spy) == 0


@pytest.mark.parametrize("flight_kind", ["missing_file", "missing_dir", "broken"])
def test_d03_flight_dir_never_falls_back_to_record(
    flight_kind, monkeypatch, tmp_path, query_spy
) -> None:
    """Before: hay FLIGHT_DIR pero no cadena valida; During: no usa fallback; After: rechaza."""
    destination = tmp_path / "destino"
    store, message_id, _ = _make_authorization(tmp_path, destination)
    if flight_kind == "missing_file":
        flight = tmp_path / "flight"
        flight.mkdir()
    elif flight_kind == "missing_dir":
        flight = tmp_path / "flight-no-existe"
    else:
        flight = tmp_path / "flight-broken"
        flight.mkdir()
        (flight / "autorizacion_cadena.json").write_text("{", encoding="ascii")
    monkeypatch.setenv("FLIGHT_DIR", str(flight))
    anchor = str(uuid.uuid4())
    _assert_level_rejection(destination, store, message_id, anchor=anchor)
    assert len(query_spy) == 0


def test_d03_valid_chain_allows_once_and_never_imports_the_module(
    monkeypatch, tmp_path, query_spy
) -> None:
    """Before: la cadena del vuelo es valida; During: consume una vez; After: no importa el modulo externo."""
    store = _authorized_level_environment(tmp_path, monkeypatch)
    destination = tmp_path / "destino"
    cfg = _config("alto")
    cfg["ensemble_registry"]["backend_keys"]["BA-X"]["model"] = "m"
    kwargs = {
        "config": cfg,
        "phase": "MANAGER_REVIEW",
        "project_root": destination,
        "peticion_usuario": CHAIN_MESSAGE_ID,
        "peticion_store_path": store,
        "peticion_anchor": CHAIN_ANCHOR_ID,
    }

    with monkeypatch.context() as envenenado:
        envenenado.setitem(sys.modules, "scripts.flight.autorizacion_fuera_vuelo", None)
        first = ed.evaluate_level_gate("p", **kwargs)
    assert first["nivel_clave"] == "premium"
    with pytest.raises(ed.LevelGateError) as excinfo:
        ed.evaluate_level_gate("p", **kwargs)
    assert excinfo.value.reason == "nivel-no-autorizado"
    assert excinfo.value.detail == "premium>medio"
    assert len(query_spy) == 0


def test_d04_externo_pago_is_rejected_before_the_record(tmp_path, query_spy) -> None:
    """Before: la clave es externa de pago; During: evalua el acceso; After: rechaza sin consultar."""
    destination = tmp_path / "destino"
    store, message_id, _ = _make_authorization(tmp_path, destination)
    kwargs = _gate_kwargs(destination, store, message_id)
    kwargs["config"] = _sol_config(access="externo_pago")

    with pytest.raises(ed.LevelGateError) as excinfo:
        ed.evaluate_level_gate("p_sol", **kwargs)

    assert excinfo.value.reason == "acceso-externo-pago"
    assert len(query_spy) == 0


def test_d05_plan_does_not_write_and_round_writes_one_line(tmp_path, query_spy) -> None:
    """Before: existe un registro valido; During: plan no consume y ronda consume; After: queda una linea."""
    destination = tmp_path / "destino"
    store, message_id, _ = _make_authorization(tmp_path, destination)
    kwargs = _gate_kwargs(destination, store, message_id)
    usage_path = destination / ".agent" / "runtime" / "authorizations" / "uso.jsonl"

    ed.evaluate_level_gate("p_sol", **kwargs, consume_authorization=False)
    assert not usage_path.exists()
    rows = ed.build_plan_rows(
        config=_sol_config(),
        profiles=["p_sol"],
        gratuitas=None,
        project_root=destination,
        phase="MANAGER_REVIEW",
        task_type=None,
        ticket=None,
        ronda=1,
        peticion_usuario=message_id,
        peticion_store_path=store,
        peticion_anchor=None,
        ignore_quarantine=False,
    )
    assert rows[0]["veredicto"] == "listo"
    assert rows[0]["autorizacion"] == "valida-no-consumida"
    assert not usage_path.exists()

    ed.evaluate_level_gate("p_sol", **kwargs, consume_authorization=True)

    lines = usage_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["superficie"] == "ensemble_dispatch"
    assert record["message_id"] == message_id


@pytest.mark.parametrize("message_id", [None, "no-es-uuid"])
def test_d06_no_anchor_needed_but_uuid_required(
    message_id, tmp_path, query_spy
) -> None:
    """Before: falta un UUID36 pero no necesariamente el ancla; During: valida formato; After: rechaza sin consulta."""
    destination = tmp_path / "destino"
    store, valid_message_id, _ = _make_authorization(tmp_path, destination)
    result = ed.evaluate_level_gate(
        "p_sol", **_gate_kwargs(destination, store, valid_message_id)
    )
    assert result["nivel_clave"] == "premium"
    query_count = len(query_spy)

    _assert_level_rejection(destination, store, message_id)
    assert len(query_spy) == query_count


def test_d07_rejection_and_plan_name_the_outside_flight_route(tmp_path) -> None:
    """Before: no hay registro; During: genera error y plan; After: ambos describen las dos vias."""
    destination = tmp_path / "destino"
    store_dir = tmp_path / "store"
    store_dir.mkdir()
    store = _build_store(store_dir)
    message_id = str(uuid.uuid4())
    kwargs = _gate_kwargs(destination, store, message_id)
    with pytest.raises(ed.LevelGateError) as excinfo:
        ed.evaluate_level_gate("p_sol", **kwargs)
    text = str(excinfo.value)
    for literal in (
        "--peticion-usuario",
        "--peticion-store-path",
        "--peticion-anchor",
        "FLIGHT_DIR",
        "<destino>/.agent/runtime/authorizations/",
    ):
        assert literal in text

    for petition in (None, str(uuid.uuid4())):
        rows = ed.build_plan_rows(
            config=_sol_config(),
            profiles=["p_sol"],
            gratuitas=None,
            project_root=destination,
            phase="MANAGER_REVIEW",
            task_type=None,
            ticket=None,
            ronda=1,
            peticion_usuario=petition,
            peticion_store_path=store,
            peticion_anchor=None,
            ignore_quarantine=False,
        )
        authorization = rows[0]["autorizacion"]
        assert "--peticion-usuario" in authorization
        assert "<destino>/.agent/runtime/authorizations/" in authorization
        assert "FLIGHT_DIR" in authorization


@pytest.mark.parametrize("failure", ["missing", "raising"])
def test_d08_missing_or_failing_module_is_a_plain_rejection(
    failure, monkeypatch, tmp_path
) -> None:
    """Before: la consulta externa no esta disponible; During: captura el fallo; After: devuelve rechazo simple."""
    destination = tmp_path / "destino"
    store, message_id, _ = _make_authorization(tmp_path, destination)
    if failure == "missing":
        monkeypatch.setitem(
            sys.modules, "scripts.flight.autorizacion_fuera_vuelo", None
        )
    else:

        def fail(**kwargs):
            raise RuntimeError("fallo de consulta")

        monkeypatch.setattr(aff, "consultar_autorizacion_fuera_vuelo", fail)

    with pytest.raises(ed.LevelGateError) as excinfo:
        ed.evaluate_level_gate("p_sol", **_gate_kwargs(destination, store, message_id))

    assert excinfo.value.reason == "nivel-no-autorizado"
    assert excinfo.value.detail == "premium>medio"
