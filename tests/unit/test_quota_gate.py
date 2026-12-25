import builtins
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[2]
GATE_PATH = ROOT / "scripts" / "flight" / "quota_gate.py"
REGISTRY_PATH = ROOT / "scripts" / "flight" / "registry_ops.py"


def load_module(name, path):
    """Load a module from the repository path used by the test.

    Before: ``path`` identifies a Python module in this repository.
    During: import the module through its file location without changing sys.path.
    After: return the loaded module for direct contract-level tests.
    """
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


quota_gate = load_module("quota_gate_test_module", GATE_PATH)
registry_ops = load_module("registry_ops_quota_gate_test_module", REGISTRY_PATH)


def _expected_lens_pair(document, author_family):
    """Derive the first two eligible lens families from the live declaration.

    Before: ``document`` contains the configured lens staircase and the author's
        family is known or explicitly unavailable.
    During: reproduce the production eligibility filter without importing the
        production resolver or quota gate.
    After: return the first two distinct eligible lens labels in staircase order.
    """
    staircase = document["asignaciones"]["lentes_p34"]
    levels = {"base": 0, "medio": 1, "alto": 2}
    allowed = levels[staircase["nivel"]]
    excluded = set(
        document["ensemble_registry"]["eligible_coverage"]["MANAGER_REVIEW:repo_motor"][
            "excluded_backend_keys"
        ]
    )
    backend_keys = document["ensemble_registry"]["backend_keys"]
    author_key = (author_family or "").casefold()
    seen_keys = set()
    seen_families = set()
    selected = []
    for candidate in staircase["candidatos"]:
        key = candidate.get("backend_key") or candidate.get("registro_backend_key")
        if not key or key in seen_keys or key in excluded:
            continue
        seen_keys.add(key)
        marker = candidate.get("cuenta_como_lente")
        explicit_coverage = isinstance(marker, dict) and bool(marker.get("messageId"))
        if candidate.get("auto_select") is False and not explicit_coverage:
            continue
        entry = backend_keys[key]
        family = entry["family"]
        family_key = family.casefold()
        if family_key == author_key or family_key in seen_families:
            continue
        entry_levels = entry.get("niveles") or [entry.get("nivel")]
        if not explicit_coverage and not any(
            levels[level] <= allowed for level in entry_levels
        ):
            continue
        selected.append(f"{entry['backend']}|{entry['model']}")
        seen_families.add(family_key)
        if len(selected) == 2:
            return selected
    raise AssertionError("la escalera no tiene dos familias elegibles")


def _lentes_previstas_json(role="implantacion"):
    """Return the current planned pair for the alta scenario under test.

    Before: the test root contains the agents.json used by registry_ops.
    During: resolve the implantacion author family when that scenario has a
        canonical author; other receipt scenarios retain an unverifiable family.
    After: return the pair encoded as the alta CLI expects it.
    """
    document = json.loads(
        (ROOT / ".agent" / "config" / "agents.json").read_text(encoding="utf-8")
    )
    author_family = None
    if role == "implantacion":
        author_candidate = document["asignaciones"]["im.builder"]["candidatos"][0]
        author_family = author_candidate.get("familia")
        if not author_family:
            author_key = author_candidate["backend_key"]
            author_family = document["ensemble_registry"]["backend_keys"][author_key][
                "family"
            ]
    return json.dumps(_expected_lens_pair(document, author_family))


def roster_for(*, status="VERIFICADA", accounts=None, supervisor="supervisor"):
    """Build a small roster fixture for quota gate tests.

    Before: callers provide optional map status, account names, and supervisor identity.
    During: create the minimum quota/account_policy structure consumed by the gate.
    After: return an independent JSON-like roster dictionary.
    """
    accounts = accounts or {
        "target-instance": "target",
        "supervisor-instance": supervisor,
    }
    return {
        "quota": {
            "soft_freeze_block_pct": 92,
            "hard_stop_block_pct": 97,
            "account_policy": {
                "provider_map": accounts,
                "provider_map_status": status,
                "supervisor_account": supervisor,
                "preferred_account": "preferred",
                "harbor_account": "harbor",
            },
        }
    }


def payload_for(*entries):
    """Build a schema-v2-like payload with the supplied account entries.

    Before: entries are account dictionaries containing at least ``cuenta`` and ``block_pct``.
    During: add the stable schema and harmless codex/rc metadata.
    After: return a payload accepted by ``evaluate`` and ``pick_account``.
    """
    return {
        "QUOTA_JSON_SCHEMA": 2,
        "accounts": [
            {
                "cuenta": entry["cuenta"],
                "en_censo": True,
                "estado_operativo": "NORMAL",
                "calidad_medida": "OK",
                "block_pct": entry["block_pct"],
                "ventana_peor": "weekly",
                "ventanas": [],
            }
            | entry
            for entry in entries
        ],
        "codex": [{"primary_pct": 0, "weekly_pct": 0, "resets": [], "medido": True}],
        "rc_info": 0,
        "fallbacks": [],
    }


def test_quota_gate_extremos_umbral_por_cuenta(tmp_path, monkeypatch, capsys):
    """Verify OK, freeze, and hard thresholds with exact return codes.

    Before: the destination account is mapped and freshly measured at boundary values.
    During: evaluate three independent payloads against roster thresholds.
    After: return codes are exactly 0, 4, and 5 at the specified boundaries.
    """
    roster = roster_for()
    for pct, expected in ((89.99, 0), (91, 0), (92, 4), (96.99, 4), (97, 5)):
        result = quota_gate.evaluate(
            roster,
            payload_for(
                {"cuenta": "target", "block_pct": pct},
                {"cuenta": "supervisor", "block_pct": 10},
            ),
            "target-instance",
        )
        assert result["rc"] == expected
    flight_dir = tmp_path / "flight"
    flight_dir.mkdir()
    (flight_dir / "flight_roster.json").write_text(json.dumps(roster), encoding="utf-8")
    measured = payload_for(
        {"cuenta": "target", "block_pct": 10},
        {"cuenta": "supervisor", "block_pct": 10},
    )
    monkeypatch.setattr(quota_gate, "measure", lambda _flight_dir: measured)
    rc = quota_gate.main(
        ["--target-instance", "target-instance", "--flight-dir", str(flight_dir)]
    )
    output = capsys.readouterr().out.splitlines()
    assert rc == 0
    assert "QUOTA_GATE target=target-instance" in output[0]
    assert "cuenta=target" in output[0]
    assert "block_pct=10" in output[0]
    assert "rc=0" in output[0]
    filtered = json.loads(output[1])
    assert len(filtered["accounts"]) == 1
    assert filtered["accounts"][0]["cuenta"] == "target"
    assert filtered["gate"]["target_instance"] == "target-instance"
    assert filtered["gate"]["cuenta_destino"] == "target"
    assert filtered["gate"]["rc"] == 0


def test_quota_gate_extremos_no_resoluble_y_stale():
    """Verify unresolved destinations and stale measurements fail closed.

    Before: one target is absent from the provider map and one mapped target is stale.
    During: evaluate both cases without invoking a real monitor subprocess.
    After: each result has exact rc 9 and an actionable reason.
    """
    roster = roster_for()
    unresolved = quota_gate.evaluate(
        roster, payload_for({"cuenta": "other", "block_pct": 10}), "missing"
    )
    stale_payload = payload_for(
        {"cuenta": "target", "block_pct": 10, "calidad_medida": "STALE"}
    )
    stale = quota_gate.evaluate(roster, stale_payload, "target-instance")
    assert unresolved["rc"] == 9
    assert "no resoluble" in unresolved["motivo"]
    assert stale["rc"] == 9
    assert stale["motivo"] == "stale"


@pytest.mark.parametrize("source", ["gasto_local", "ninguna"])
def test_m04_gate_falla_cerrado_para_cuenta_sin_fuente_de_cupo(source):
    """m-04: el destino sin fuente no puede pasar aunque el payload traiga un porcentaje."""
    roster = roster_for(
        accounts={"target-instance": "target", "supervisor-instance": "supervisor"}
    )
    roster["quota"]["account_policy"]["account_sources"] = {"target": source}
    result = quota_gate.evaluate(
        roster,
        payload_for(
            {"cuenta": "target", "block_pct": 10},
            {"cuenta": "supervisor", "block_pct": 10},
        ),
        "target-instance",
        supervision_policy=quota_gate.SUPERVISION_DEFERRED,
    )
    assert result["rc"] == 9
    assert "target" in result["motivo"]
    assert source in result["motivo"]
    assert "SIN_FUENTE_CUPO" in result["motivo"]


def test_m04_gate_target_monitor_no_queda_contaminado_por_otra_fuente():
    """m-04: el destino monitor conserva su rc aunque otra cuenta no tenga fuente."""
    roster = roster_for(
        accounts={
            "target-instance": "target",
            "other-instance": "other",
            "supervisor-instance": "supervisor",
        }
    )
    roster["quota"]["account_policy"]["account_sources"] = {"other": "ninguna"}
    result = quota_gate.evaluate(
        roster,
        payload_for(
            {"cuenta": "target", "block_pct": 10},
            {"cuenta": "other", "block_pct": None, "calidad_medida": "NO_MEDIDO"},
            {"cuenta": "supervisor", "block_pct": 10},
        ),
        "target-instance",
        supervision_policy=quota_gate.SUPERVISION_DEFERRED,
    )
    assert result["rc"] == 0 and result["cuenta"]["cuenta"] == "target"


def test_m05_gate_sonda_repite_causa_de_payload_no_medido():
    """m-05: una sonda no medida conserva su causa específica en el gate."""
    roster = roster_for(
        accounts={"target-instance": "codex", "supervisor-instance": "supervisor"}
    )
    roster["quota"]["account_policy"]["account_sources"] = {"codex": "sonda_codex"}
    payload = payload_for(
        {"cuenta": "codex", "block_pct": None, "calidad_medida": "NO_MEDIDO"},
        {"cuenta": "supervisor", "block_pct": 10},
    )
    payload["fuentes_cupo"] = {
        "codex": {"fuente": "sonda_codex", "causa": "SONDA_NO_MEDIDA"}
    }
    result = quota_gate.evaluate(
        roster,
        payload,
        "target-instance",
        supervision_policy=quota_gate.SUPERVISION_DEFERRED,
    )
    assert result["rc"] == 9 and "SONDA_NO_MEDIDA" in result["motivo"]


def test_m04_measure_conserva_payload_de_fuente_declarada_para_el_motivo(
    tmp_path, monkeypatch
):
    """m-04: measure no pierde la causa declarada al recibir rc 9 del tick."""
    flight_dir = tmp_path / "flight"
    flight_dir.mkdir()
    payload = {
        "QUOTA_JSON_SCHEMA": 2,
        "accounts": [
            {"cuenta": "target", "calidad_medida": "NO_MEDIDO", "block_pct": None}
        ],
        "fuentes_cupo": {
            "target": {"fuente": "gasto_local", "causa": "SIN_FUENTE_CUPO"}
        },
    }
    monkeypatch.setattr(
        quota_gate.subprocess,
        "run",
        lambda *args, **kwargs: type(
            "Completed", (), {"returncode": 9, "stdout": json.dumps(payload)}
        )(),
    )
    assert quota_gate.measure(flight_dir) == payload


def test_m04_gate_fuente_invalida_ajena_bloquea_target_sano(
    tmp_path, monkeypatch, capsys
):
    """m-04: una fuente invalida ajena no puede ocultarse ante un target sano."""
    flight_dir = tmp_path / "flight"
    flight_dir.mkdir()
    roster = roster_for(
        accounts={
            "claudeAgent": "brabander",
            "claudeAgent_alvarovans": "alvarovans",
            "mala": "badacct",
        }
    )
    roster["quota"]["account_policy"]["account_sources"] = {
        "badacct": "fuente_desconocida"
    }
    (flight_dir / "flight_roster.json").write_text(json.dumps(roster), encoding="utf-8")
    payload = {
        "QUOTA_JSON_SCHEMA": 2,
        "accounts": [
            {"cuenta": "brabander", "calidad_medida": "OK", "block_pct": 42},
            {"cuenta": "badacct", "calidad_medida": "NO_MEDIDO", "block_pct": None},
        ],
        "fuentes_cupo": {
            "brabander": {"fuente": "monitor"},
            "badacct": {
                "fuente": "fuente_desconocida",
                "causa": "FUENTE_INVALIDA",
            },
        },
    }
    monkeypatch.setattr(
        quota_gate.subprocess,
        "run",
        lambda *args, **kwargs: type(
            "Completed", (), {"returncode": 9, "stdout": json.dumps(payload)}
        )(),
    )

    rc = quota_gate.main(
        [
            "--target-instance",
            "claudeAgent",
            "--flight-dir",
            str(flight_dir),
            "--supervision-policy",
            "deferred",
        ]
    )
    output = capsys.readouterr().out
    assert rc == 9
    assert "badacct" in output and "no medidas" in output


def test_m04_fuera_de_censo_invisible_bloquea_junto_a_gap_visible(
    tmp_path, monkeypatch
):
    """m-04: una causa invisible fuera de censo bloquea junto a un gap visible permitido."""
    flight_dir = tmp_path / "flight"
    flight_dir.mkdir()
    payload = {
        "QUOTA_JSON_SCHEMA": 2,
        "accounts": [
            {"cuenta": "local", "calidad_medida": "NO_MEDIDO", "block_pct": None}
        ],
        "fuentes_cupo": {
            "local": {"fuente": "gasto_local", "causa": "SIN_FUENTE_CUPO"},
            "ghost": {
                "fuente": "monitor",
                "causa": "CUENTA_FUERA_DE_CENSO",
            },
        },
    }
    monkeypatch.setattr(
        quota_gate.subprocess,
        "run",
        lambda *args, **kwargs: type(
            "Completed", (), {"returncode": 9, "stdout": json.dumps(payload)}
        )(),
    )

    with pytest.raises(quota_gate.NoMedidoError, match="local"):
        quota_gate.measure(flight_dir)


def test_quota_gate_medida_fresca_subprocess(tmp_path, monkeypatch):  # noqa: C901
    """Verify fresh quota_tick invocation and subprocess failure labeling.

    Before: a temporary flight directory contains only the fixture roster.
    During: spy on the real subprocess call site and reject cache-file opens.
    After: argv is complete and a nonzero tick rc becomes exact rc 9 with its rc.
    """
    flight_dir = tmp_path / "flight"
    flight_dir.mkdir()
    (flight_dir / "flight_roster.json").write_text("{}", encoding="utf-8")
    calls = []

    valid_stdout = json.dumps(
        {
            "QUOTA_JSON_SCHEMA": 2,
            "accounts": [{"cuenta": "other", "calidad_medida": "OK", "block_pct": 99}],
        }
    )

    def fake_run(argv, **kwargs):
        calls.append((argv, kwargs))
        return type("Completed", (), {"returncode": 5, "stdout": valid_stdout})()

    monkeypatch.setattr(quota_gate.subprocess, "run", fake_run)
    real_open = builtins.open

    def guarded_open(*args, **kwargs):
        if "quota_last" in str(args[0]):
            raise AssertionError("quota_last.txt must not be opened")
        return real_open(*args, **kwargs)

    monkeypatch.setattr(builtins, "open", guarded_open)
    measured = quota_gate.measure(flight_dir)
    assert measured["QUOTA_JSON_SCHEMA"] == 2
    assert measured["accounts"][0]["block_pct"] == 99
    assert calls
    assert str(calls[0][0][0]).endswith("python.exe") or str(calls[0][0][0]).endswith(
        "python"
    )
    assert "quota_tick.py" in str(calls[0][0][1])
    assert "--json" in calls[0][0]
    assert "--flight-dir" in calls[0][0]

    def timeout_run(*args, **kwargs):
        raise quota_gate.subprocess.TimeoutExpired(
            cmd="quota_tick.py", timeout=quota_gate.TIMEOUT_S
        )

    monkeypatch.setattr(quota_gate.subprocess, "run", timeout_run)
    with pytest.raises(quota_gate.NoMedidoError, match="TimeoutExpired"):
        quota_gate.measure(flight_dir)

    stale_stdout = json.dumps(
        {
            "QUOTA_JSON_SCHEMA": 2,
            "accounts": [{"cuenta": "brabander", "calidad_medida": "STALE"}],
        }
    )

    def stale_run(*args, **kwargs):
        return type("Completed", (), {"returncode": 9, "stdout": stale_stdout})()

    monkeypatch.setattr(quota_gate.subprocess, "run", stale_run)
    with pytest.raises(quota_gate.NoMedidoError, match="brabander"):
        quota_gate.measure(flight_dir)

    other_hard_stdout = json.dumps(
        {
            "QUOTA_JSON_SCHEMA": 2,
            "accounts": [{"cuenta": "other", "calidad_medida": "OK", "block_pct": 99}],
        }
    )

    def other_hard_run(*args, **kwargs):
        return type("Completed", (), {"returncode": 9, "stdout": other_hard_stdout})()

    monkeypatch.setattr(quota_gate.subprocess, "run", other_hard_run)
    with pytest.raises(quota_gate.NoMedidoError) as other_hard_error:
        quota_gate.measure(flight_dir)
    assert str(other_hard_error.value) == (
        "quota_tick subprocess rc=9: sin cuentas stale/no medidas"
    )
    assert "no JSON parseable" not in str(other_hard_error.value)

    def invalid_run(*args, **kwargs):
        return type("Completed", (), {"returncode": 9, "stdout": "not json"})()

    monkeypatch.setattr(quota_gate.subprocess, "run", invalid_run)
    with pytest.raises(quota_gate.NoMedidoError, match="salida no JSON parseable"):
        quota_gate.measure(flight_dir)

    def invalid_hard_run(*args, **kwargs):
        return type(
            "Completed",
            (),
            {
                "returncode": 5,
                "stdout": json.dumps(
                    {"accounts": [{"cuenta": "other", "block_pct": 10}]}
                ),
            },
        )()

    monkeypatch.setattr(quota_gate.subprocess, "run", invalid_hard_run)
    with pytest.raises(quota_gate.NoMedidoError) as invalid_hard_error:
        quota_gate.measure(flight_dir)
    assert str(invalid_hard_error.value) == (
        "quota_tick subprocess rc=5: salida sin JSON v2 con accounts"
    )

    invalid_schema_stdout = json.dumps(
        {"accounts": [{"cuenta": "other", "calidad_medida": "OK", "block_pct": 10}]}
    )

    def invalid_schema_run(*args, **kwargs):
        return type(
            "Completed", (), {"returncode": 9, "stdout": invalid_schema_stdout}
        )()

    monkeypatch.setattr(quota_gate.subprocess, "run", invalid_schema_run)
    with pytest.raises(quota_gate.NoMedidoError) as invalid_schema_9:
        quota_gate.measure(flight_dir)
    assert str(invalid_schema_9.value) == (
        "quota_tick subprocess rc=9: salida sin JSON v2 con accounts"
    )

    def invalid_schema_zero_run(*args, **kwargs):
        return type(
            "Completed", (), {"returncode": 0, "stdout": invalid_schema_stdout}
        )()

    monkeypatch.setattr(quota_gate.subprocess, "run", invalid_schema_zero_run)
    with pytest.raises(quota_gate.NoMedidoError) as invalid_schema_0:
        quota_gate.measure(flight_dir)
    assert str(invalid_schema_0.value) == (
        "quota_tick subprocess rc=0: salida sin JSON v2 con accounts"
    )


def test_quota_gate_supervision_strict(tmp_path, monkeypatch, capsys):
    """Verify strict supervision is default, healthy, and fail-closed when absent.

    Before: destination and supervisor entries are independently measurable.
    During: evaluate hard, healthy, and missing-supervisor payloads without a flag.
    After: exact codes are 5, 0, and 9, with supervision reasons where applicable.
    """
    roster = roster_for()
    hard = quota_gate.evaluate(
        roster,
        payload_for(
            {"cuenta": "target", "block_pct": 10},
            {"cuenta": "supervisor", "block_pct": 98},
        ),
        "target-instance",
    )
    healthy = quota_gate.evaluate(
        roster,
        payload_for(
            {"cuenta": "target", "block_pct": 10},
            {"cuenta": "supervisor", "block_pct": 50},
        ),
        "target-instance",
    )
    hard_at_limit = quota_gate.evaluate(
        roster,
        payload_for(
            {"cuenta": "target", "block_pct": 10},
            {"cuenta": "supervisor", "block_pct": 97},
        ),
        "target-instance",
    )
    missing = quota_gate.evaluate(
        roster, payload_for({"cuenta": "target", "block_pct": 10}), "target-instance"
    )
    assert hard["rc"] == 5
    assert "supervision" in hard["motivo"]
    assert healthy["rc"] == 0
    assert hard_at_limit["rc"] == 5
    assert "supervision" in hard_at_limit["motivo"]
    assert missing["rc"] == 9
    assert missing["motivo"] == "supervision: sin medicion"

    numeric_target = quota_gate.evaluate(
        roster,
        payload_for(
            {"cuenta": "target", "block_pct": "12"},
            {"cuenta": "supervisor", "block_pct": 10},
        ),
        "target-instance",
    )
    numeric_supervisor = quota_gate.evaluate(
        roster,
        payload_for(
            {"cuenta": "target", "block_pct": 10},
            {"cuenta": "supervisor", "block_pct": "12"},
        ),
        "target-instance",
    )
    assert numeric_target["rc"] == 9
    assert "block_pct no numerico" in numeric_target["motivo"]
    assert numeric_supervisor["rc"] == 9
    assert "block_pct no numerico" in numeric_supervisor["motivo"]

    flight_dir = tmp_path / "flight"
    flight_dir.mkdir()
    (flight_dir / "flight_roster.json").write_text(json.dumps(roster), encoding="utf-8")
    main_payload = payload_for(
        {"cuenta": "target", "block_pct": 10},
        {"cuenta": "supervisor", "block_pct": 98},
    )
    monkeypatch.setattr(quota_gate, "measure", lambda _flight_dir: main_payload)
    default_rc = quota_gate.main(
        ["--target-instance", "target-instance", "--flight-dir", str(flight_dir)]
    )
    default_output = capsys.readouterr().out
    assert default_rc == 5
    assert "motivo=supervision" in default_output

    roster_without_supervisor = json.loads(json.dumps(roster))
    policy = roster_without_supervisor["quota"]["account_policy"]
    del policy["supervisor_account"]
    roster_without_supervisor["quota"]["reserve_for_orquestadora"] = (
        "coordinadora de prosa"
    )
    roster_with_reserve = json.loads(json.dumps(roster_without_supervisor))
    roster_with_reserve["quota"]["reserve_for_orquestadora"] = "supervisor"
    reserve_ok = quota_gate.evaluate(
        roster_with_reserve,
        payload_for(
            {"cuenta": "target", "block_pct": 10},
            {"cuenta": "supervisor", "block_pct": 10},
        ),
        "target-instance",
    )
    reserve_hard = quota_gate.evaluate(
        roster_with_reserve,
        payload_for(
            {"cuenta": "target", "block_pct": 10},
            {"cuenta": "supervisor", "block_pct": 98},
        ),
        "target-instance",
    )
    assert reserve_ok["rc"] == 0
    assert reserve_ok["supervision"]["cuenta"] == "supervisor"
    assert reserve_hard["rc"] == 5
    assert "supervision" in reserve_hard["motivo"]
    explicit_payload = payload_for(
        {"cuenta": "target", "block_pct": 10},
        {"cuenta": "supervisor", "block_pct": 98},
    )
    explicit = quota_gate.evaluate(
        roster_without_supervisor,
        explicit_payload,
        "target-instance",
        supervisor_instance="supervisor-instance",
    )
    no_explicit = quota_gate.evaluate(
        roster_without_supervisor, explicit_payload, "target-instance"
    )
    assert explicit["rc"] == 5
    assert "supervision" in explicit["motivo"]
    assert no_explicit["rc"] == 9
    assert "supervision" in no_explicit["motivo"]


def test_quota_gate_mapa_reserva_strict_reserva():
    """Verify unverified-map reserve quality for a named account.

    Before: the roster marks its provider map as unverified.
    During: evaluate a named mapped account and a strict-map invocation.
    After: reserve is visible and normal by default, while strict-map returns 9.
    """
    roster = roster_for(status="NO VERIFICADA POR CONFIG OFICIAL")
    payload = payload_for(
        {"cuenta": "target", "block_pct": 10}, {"cuenta": "supervisor", "block_pct": 10}
    )
    reserve = quota_gate.evaluate(roster, payload, "target-instance")
    assert reserve["rc"] == 0
    assert reserve["cuenta"]["calidad_medida"] == "RESERVA"
    assert "mapa no verificado: RESERVA" in reserve["motivo"]


def test_quota_gate_mapa_reserva_strict():
    """Verify strict-map rejection and an unmapped destination.

    Before: the roster marks its provider map as unverified.
    During: evaluate strict reserve and an outside-map target.
    After: both outcomes are exact rc 9 fail-closed results.
    """
    roster = roster_for(status="NO VERIFICADA POR CONFIG OFICIAL")
    payload = payload_for(
        {"cuenta": "target", "block_pct": 10}, {"cuenta": "supervisor", "block_pct": 10}
    )
    strict = quota_gate.evaluate(roster, payload, "target-instance", strict_map=True)
    outside = quota_gate.evaluate(roster, payload, "outside")
    assert strict["rc"] == 9
    assert strict["motivo"] == "mapa no verificado (strict-map)"
    assert outside["rc"] == 9


def test_quota_gate_m03_bloquea_dimension_sesiones_o_subagentes_ausente():
    """Reject a concurrency evaluation when a declared dimension is absent."""
    roster = roster_for()
    roster["sessions"] = {"implantacion-1": {"type": "implantacion"}}
    payload = payload_for(
        {"cuenta": "target", "block_pct": 10},
        {"cuenta": "supervisor", "block_pct": 10},
    )
    payload["dimensions"] = {
        "sesiones": {"estado": "OK", "causas": []},
        "subagentes": {"estado": "OK", "causas": []},
    }

    for dimension in ("sesiones", "subagentes"):
        candidate = json.loads(json.dumps(payload))
        del candidate["dimensions"][dimension]
        result = quota_gate.evaluate(
            roster, candidate, "target-instance", increase_concurrency=True
        )
        assert result["rc"] == 9
        assert dimension in result["motivo"]


def test_quota_gate_dimensiones_solo_bloquean_con_aumento_y_solo_target():
    """Default launches keep BASE behavior; concurrency checks inspect only target account."""
    roster = roster_for()
    roster["sessions"] = {
        "implantacion-1": {"type": "implantacion"},
    }
    payload = payload_for(
        {"cuenta": "target", "block_pct": 10},
        {"cuenta": "supervisor", "block_pct": 10},
    )
    payload["dimensions"] = {
        "sesiones": {
            "estado": "NO_MEDIDO",
            "causas": ["sesion_sin_cuenta"],
        },
        "subagentes": {
            "estado": "NO_MEDIDO",
            "causas": ["subagente_cuenta_no_resoluble"],
        },
    }
    payload["sesiones"] = [
        {"sesion": "target-session", "cuenta": "target", "calidad_medida": "OK"},
        {"sesion": "other-session", "cuenta": None, "calidad_medida": "NO_MEDIDO"},
    ]
    payload["subagentes"] = [
        {
            "subagente": "target-session:builder",
            "sesion": "target-session",
            "cuenta": "target",
            "calidad_medida": "OK",
        },
        {
            "subagente": "other-session:builder",
            "sesion": "other-session",
            "cuenta": None,
            "calidad_medida": "NO_MEDIDO",
        },
    ]

    ordinary = quota_gate.evaluate(roster, payload, "target-instance")
    increase = quota_gate.evaluate(
        roster,
        payload,
        "target-instance",
        increase_concurrency=True,
    )
    assert ordinary["rc"] == 0
    assert increase["rc"] == 0

    payload["sesiones"][0]["cuenta"] = None
    payload["subagentes"][0]["cuenta"] = None
    rejected = quota_gate.evaluate(
        roster,
        payload,
        "target-instance",
        increase_concurrency=True,
    )
    assert rejected["rc"] == 9
    assert "sesiones" in rejected["motivo"] or "subagentes" in rejected["motivo"]


def test_quota_gate_cli_declara_flag_explicito_de_aumento():
    """Expose the concurrency check as an opt-in parser flag."""
    parsed = quota_gate._parser().parse_args(
        [
            "--target-instance",
            "target-instance",
            "--flight-dir",
            "flight",
            "--aumento-concurrencia",
        ]
    )
    assert parsed.aumento_concurrencia is True


def test_quota_gate_aumento_rechaza_sesion_que_excede_cupo_de_tipo(
    tmp_path, monkeypatch, capsys
):
    """Reject a target account whose third active session exceeds two declared slots."""
    roster = roster_for(
        accounts={"claudeAgent_alvarovans": "alvarovans"},
        supervisor="alvarovans",
    )
    roster["sessions"] = {
        "implantacion-1": {"type": "implantacion"},
        "implantacion-2": {"type": "implantacion"},
    }
    payload = payload_for(
        {"cuenta": "alvarovans", "block_pct": 10},
    )
    payload["dimensions"] = {
        "sesiones": {"estado": "NO_MEDIDO", "causas": ["sesion_excede_cupo"]},
        "subagentes": {"estado": "NO_MEDIDO", "causas": ["sesion_excede_cupo"]},
    }
    payload["sesiones"] = [
        {
            "sesion": "IM-302",
            "cuenta": "alvarovans",
            "calidad_medida": "OK",
            "block_pct": 10,
        },
        {
            "sesion": "IM-303",
            "cuenta": "alvarovans",
            "calidad_medida": "OK",
            "block_pct": 10,
        },
        {
            "sesion": "IM-ROGUE-REALISTA",
            "cuenta": "alvarovans",
            "calidad_medida": "NO_MEDIDO",
            "block_pct": None,
            "causa": "sesion_excede_cupo",
        },
    ]
    payload["subagentes"] = [
        {
            "subagente": "IM-302:im.builder",
            "sesion": "IM-302",
            "cuenta": "alvarovans",
            "calidad_medida": "OK",
            "block_pct": 10,
        },
        {
            "subagente": "IM-303:im.builder",
            "sesion": "IM-303",
            "cuenta": "alvarovans",
            "calidad_medida": "OK",
            "block_pct": 10,
        },
        {
            "subagente": "IM-ROGUE-REALISTA:im.builder",
            "sesion": "IM-ROGUE-REALISTA",
            "cuenta": "alvarovans",
            "calidad_medida": "NO_MEDIDO",
            "block_pct": None,
            "causa": "sesion_excede_cupo",
        },
    ]

    result = quota_gate.evaluate(
        roster,
        payload,
        "claudeAgent_alvarovans",
        increase_concurrency=True,
    )

    assert result["rc"] == 9
    assert "sesion_excede_cupo" in result["motivo"]

    flight_dir = tmp_path / "flight"
    flight_dir.mkdir()
    (flight_dir / "flight_roster.json").write_text(json.dumps(roster), encoding="utf-8")
    monkeypatch.setattr(quota_gate, "measure", lambda _flight_dir: payload)
    cli_rc = quota_gate.main(
        [
            "--target-instance",
            "claudeAgent_alvarovans",
            "--flight-dir",
            str(flight_dir),
            "--aumento-concurrencia",
        ]
    )
    cli_output = capsys.readouterr().out
    assert cli_rc == 9
    assert "sesion_excede_cupo" in cli_output


def test_quota_gate_m04_payload_legacy_sin_censo_nuevo_sigue_siendocompatible():
    """Keep old account-only rosters compatible while no new dimension is declared."""
    result = quota_gate.evaluate(
        roster_for(),
        payload_for(
            {"cuenta": "target", "block_pct": 10},
            {"cuenta": "supervisor", "block_pct": 10},
        ),
        "target-instance",
    )
    assert result["rc"] == 0


def _alta_args(rc, *, role="implantacion", code="IM-1"):
    """Build complete parser-shaped alta arguments for receipt tests.

    Before: ``rc`` is the optional quota gate return code.
    During: populate every optional field consumed by ``_session_for_alta``.
    After: return a namespace equivalent to the alta parser result.
    """
    return SimpleNamespace(
        code=code,
        role=role,
        slot="s",
        thread_id="t",
        started="2026-11-12T10:00:00+01:00",
        status="ACTIVA",
        celda='{"builder":"codex"}',
        nota=None,
        started_nota=None,
        supersedes=None,
        reporta_a=None,
        brief=None,
        ticket="WOT-2026-111a" if role == "implantacion" else None,
        generation=None,
        launched_by=None,
        worktree=None,
        lentes_previstas=_lentes_previstas_json(role),
        quota_gate_rc=rc,
        quota_gate_waiver=None,
    )


def test_alta_quota_gate_receipt(tmp_path, capsys):
    """Verify implantacion nonzero receipt enforcement and waiver recording.

    Before: a temporary registry receives valid IM alta arguments and a cell.
    During: invoke the production alta session builder for rejecting, waiving, and absent rc.
    After: nonzero rc rejects without waiver, waiver is recorded, and omission is marked.
    """
    base = _alta_args(5)
    with pytest.raises(registry_ops.RegistryError, match="exige --quota-gate-waiver"):
        registry_ops._session_for_alta(base, {"sessions": []})
    base.quota_gate_waiver = "manual"
    waived = registry_ops._session_for_alta(base, {"sessions": []})
    assert waived["quota_gate_receipt"] == {"rc": 5, "waiver": "manual"}
    for empty_waiver in ("", "   "):
        base.quota_gate_waiver = empty_waiver
        with pytest.raises(registry_ops.RegistryError) as empty_error:
            registry_ops._session_for_alta(base, {"sessions": []})
        assert empty_error.value.code == 2
    base.quota_gate_waiver = "manual"
    registry = tmp_path / "registry.json"
    registry.write_text(json.dumps({"sessions": []}), encoding="utf-8")
    base.registry = str(registry)
    base.apply = False
    base.quota_gate_waiver = None
    with pytest.raises(registry_ops.RegistryError) as dry_run_error:
        registry_ops._handle_alta(base)
    assert dry_run_error.value.code == 2
    base.quota_gate_waiver = "manual"
    assert registry_ops._handle_alta(base) == 0
    dry_run = json.loads(capsys.readouterr().out)
    assert dry_run["quota_gate_receipt"] == {"rc": 5, "waiver": "manual"}

    triaje = _alta_args(5, role="triaje", code="TR-1")
    triaje.celda = '{"triador":"gemma4","revisor":"mimo-v2.6-flash"}'
    with pytest.raises(registry_ops.RegistryError) as triaje_error:
        registry_ops._session_for_alta(triaje, {"sessions": []})
    assert triaje_error.value.code == 2
    triaje.quota_gate_waiver = "triage manual"
    triaje_session = registry_ops._session_for_alta(triaje, {"sessions": []})
    assert triaje_session["quota_gate_receipt"] == {
        "rc": 5,
        "waiver": "triage manual",
    }

    coord = _alta_args(5, role="orquestadora", code="CO-1")
    coord_session = registry_ops._session_for_alta(coord, {"sessions": []})
    assert coord_session["quota_gate_receipt"] == {"rc": 5}


def test_alta_quota_gate_receipt_ausente():
    """Verify an implantacion alta without quota rc remains visible as absent.

    Before: a complete implantacion alta has no quota gate rc or waiver.
    During: construct the session through the production helper.
    After: the exact visible receipt is the string ``ausente``.
    """
    base = _alta_args(None)
    absent = registry_ops._session_for_alta(base, {"sessions": []})
    assert absent["quota_gate_receipt"] == "ausente"


def test_registry_parser_apply_receipt(tmp_path, capsys):
    """Verify real alta parser choices and durable quota receipt persistence.

    Before: a temporary registry, ledger, and active roster support a coord alta.
    During: parse accepted/rejected choices and apply rc 5 through the real CLI.
    After: rc 5 is accepted and persisted, while rc 7 exits argparse with 2.
    """
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "ledger.jsonl"
    roster = tmp_path / "roster.json"
    registry.write_text(json.dumps({"sessions": []}), encoding="utf-8")
    roster.write_text(
        json.dumps({"active_roles": {"orquestador": {"estado": "ACTIVO"}}}),
        encoding="utf-8",
    )
    common = [
        "alta",
        "--registry",
        str(registry),
        "--ledger",
        str(ledger),
        "--roster",
        str(roster),
        "--code",
        "CO-2",
        "--role",
        "orquestadora",
        "--slot",
        "coord-2",
        "--thread-id",
        "thread-co-2",
        "--started",
        "2026-11-12T10:00:00+01:00",
        "--status",
        "ACTIVE",
        "--by",
        "test",
        "--reason",
        "quota gate",
    ]
    parsed = registry_ops._parser().parse_args([*common, "--quota-gate-rc", "5"])
    assert parsed.quota_gate_rc == 5
    with pytest.raises(SystemExit) as invalid_choice:
        registry_ops._parser().parse_args([*common, "--quota-gate-rc", "7"])
    assert invalid_choice.value.code == 2
    assert registry_ops.main([*common, "--quota-gate-rc", "5", "--apply"]) == 0
    capsys.readouterr()
    stored = json.loads(registry.read_text(encoding="utf-8"))["sessions"][0]
    assert stored["quota_gate_receipt"] == {"rc": 5}


def _handle_alta_args(tmp_path, *, rc, role, waiver, apply):
    """Build temporary paths and arguments for direct alta handler tests.

    Before: ``tmp_path`` is an isolated test directory and the alta scenario is
        identified by its quota rc, role, waiver, and apply mode.
    During: create only the toy registry and active roster needed by the
        production handler, leaving the ledger absent until apply mutates it.
    After: return parser-shaped arguments and the temporary registry and ledger
        paths for assertions.
    """
    code = "IM-1" if role == "implantacion" else "TR-1"
    args = _alta_args(rc, role=role, code=code)
    if role == "triaje":
        args.celda = '{"triador":"gemma4","revisor":"mimo-v2.6-flash"}'
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "ledger.jsonl"
    roster = tmp_path / "roster.json"
    registry.write_text(json.dumps({"sessions": []}), encoding="utf-8")
    roster.write_text(
        json.dumps({"active_roles": {"orquestador": {"estado": "ACTIVO"}}}),
        encoding="utf-8",
    )
    args.registry = str(registry)
    args.ledger = str(ledger)
    args.roster = str(roster)
    args.by = "test"
    args.reason = "quota gate"
    args.apply = apply
    args.quota_gate_waiver = waiver
    return args, registry, ledger


@pytest.mark.parametrize("role", ("implantacion", "triaje"))
def test_163h_rc3_without_waiver_is_accepted(role) -> None:
    """Accept rc 3 without a waiver for IM and TR.

    Before: an IM or TR alta carries quota-gate rc 3 and no waiver.
    During: build the session through the production validation helper.
    After: the accepted receipt contains exactly rc 3.
    """
    args = _alta_args(3, role=role, code="IM-1" if role == "implantacion" else "TR-1")
    if role == "triaje":
        args.celda = '{"triador":"gemma4","revisor":"mimo-v2.6-flash"}'
    session = registry_ops._session_for_alta(args, {"sessions": []})
    assert session["quota_gate_receipt"] == {"rc": 3}


@pytest.mark.parametrize("role", ("implantacion", "triaje"))
@pytest.mark.parametrize("apply", (False, True))
@pytest.mark.parametrize("waiver", (None, "manual"))
def test_163h_rc3_warns_once_on_stderr(
    tmp_path, capsys, monkeypatch, role, apply, waiver
) -> None:
    """Warn once for rc 3 in simulation and apply modes.

    Before: a toy IM or TR registry receives rc 3 with either waiver state.
    During: invoke the production alta handler while isolating the state DB.
    After: rc 0, one AVISO line, unchanged stdout contract, and the expected
        receipt persistence are observed.
    """
    monkeypatch.setenv("T3_STATE_DB", str(tmp_path / "no_existe.sqlite"))
    args, registry, _ledger = _handle_alta_args(
        tmp_path, rc=3, role=role, waiver=waiver, apply=apply
    )
    before = registry.read_bytes()
    assert registry_ops._handle_alta(args) == 0
    captured = capsys.readouterr()
    warning_lines = [
        line for line in captured.err.splitlines() if "quota-gate-rc=3" in line
    ]
    assert len(warning_lines) == 1
    assert warning_lines[0].startswith("registry_ops: AVISO")
    assert "quota-gate-rc" not in captured.out
    expected = {"rc": 3}
    if waiver is not None:
        expected["waiver"] = waiver
    if apply:
        assert captured.out == ""
        stored = json.loads(registry.read_text(encoding="utf-8"))["sessions"][0]
        assert stored["quota_gate_receipt"] == expected
    else:
        assert json.loads(captured.out)["quota_gate_receipt"] == expected
        assert registry.read_bytes() == before


@pytest.mark.parametrize("rc", (4, 5, 9))
@pytest.mark.parametrize("role", ("implantacion", "triaje"))
@pytest.mark.parametrize("apply", (False, True))
def test_163h_other_rcs_without_waiver_still_reject(
    tmp_path, capsys, monkeypatch, rc, role, apply
) -> None:
    """Keep rc 4, 5, and 9 rejection behavior without a waiver.

    Before: a toy IM or TR registry receives a nonzero blocking rc without a
        quota waiver.
    During: invoke the production alta handler in both modes.
    After: rc 2 is raised and no registry, ledger, or rc 3 warning is written.
    """
    monkeypatch.setenv("T3_STATE_DB", str(tmp_path / "no_existe.sqlite"))
    args, registry, ledger = _handle_alta_args(
        tmp_path, rc=rc, role=role, waiver=None, apply=apply
    )
    before = registry.read_bytes()
    with pytest.raises(registry_ops.RegistryError) as error:
        registry_ops._handle_alta(args)
    captured = capsys.readouterr()
    assert error.value.code == 2
    assert registry.read_bytes() == before
    assert not ledger.exists()
    assert not any("quota-gate-rc=3" in line for line in captured.err.splitlines())


@pytest.mark.parametrize("role", ("implantacion", "triaje"))
def test_163h_rc3_waiver_is_recorded(role) -> None:
    """Preserve a supplied rc 3 waiver in the receipt.

    Before: an IM or TR alta carries rc 3 and the manual waiver.
    During: validate the session through the production helper.
    After: both receipt fields remain recorded.
    """
    args = _alta_args(3, role=role, code="IM-1" if role == "implantacion" else "TR-1")
    if role == "triaje":
        args.celda = '{"triador":"gemma4","revisor":"mimo-v2.6-flash"}'
    args.quota_gate_waiver = "manual"
    session = registry_ops._session_for_alta(args, {"sessions": []})
    assert session["quota_gate_receipt"] == {"rc": 3, "waiver": "manual"}


@pytest.mark.parametrize("role", ("implantacion", "triaje"))
@pytest.mark.parametrize("waiver", ("", "   "))
def test_163h_rc3_empty_waiver_still_rejects(role, waiver) -> None:
    """Reject empty rc 3 waivers before quota exemption is considered.

    Before: an IM or TR alta carries rc 3 and an empty waiver string.
    During: validate the session through the production helper.
    After: the existing invalid-argument error remains rc 2.
    """
    args = _alta_args(3, role=role, code="IM-1" if role == "implantacion" else "TR-1")
    if role == "triaje":
        args.celda = '{"triador":"gemma4","revisor":"mimo-v2.6-flash"}'
    args.quota_gate_waiver = waiver
    with pytest.raises(registry_ops.RegistryError) as error:
        registry_ops._session_for_alta(args, {"sessions": []})
    assert error.value.code == 2


@pytest.mark.parametrize(
    ("role", "rc"),
    (
        ("implantacion", 0),
        ("implantacion", None),
        ("triaje", 0),
        ("triaje", None),
        ("orquestadora", 3),
    ),
)
@pytest.mark.parametrize("apply", (False, True))
def test_163h_no_quota_warning_elsewhere(
    tmp_path, capsys, monkeypatch, role, rc, apply
) -> None:
    """Avoid the rc 3 warning outside the IM/TR rc 3 case.

    Before: an alta uses rc 0, no rc, or coordinator role with rc 3.
    During: invoke the production handler against isolated toy state.
    After: the alta succeeds without any quota warning line.
    """
    monkeypatch.setenv("T3_STATE_DB", str(tmp_path / "no_existe.sqlite"))
    args, _registry, _ledger = _handle_alta_args(
        tmp_path, rc=rc, role=role, waiver=None, apply=apply
    )
    assert registry_ops._handle_alta(args) == 0
    captured = capsys.readouterr()
    assert not any("quota-gate-rc" in line for line in captured.err.splitlines())


@pytest.mark.skipif(
    sys.platform != "win32", reason="quota_tick monitor path is Windows PowerShell"
)
def test_cli_monitor_false_boundaries(tmp_path):
    """Exercise the real gate and quota_tick with a temporary PowerShell monitor.

    Before: a Windows flight has a schema-compatible roster and fake monitor script.
    During: run the real CLI over destination and supervision boundary scenarios.
    After: exact process return codes and human-readable reasons are asserted.
    """
    flight_dir = tmp_path / "flight"
    flight_dir.mkdir()
    roster = {
        "quota": {
            "soft_freeze_block_pct": 92,
            "hard_stop_block_pct": 97,
            "account_policy": {
                "provider_map": {
                    "claudeAgent": "brabander",
                    "claudeAgent_alvarovans": "alvarovans",
                },
                "provider_map_status": "VERIFICADA",
                "preferred_account": "brabander",
                "harbor_account": "alvarovans",
                "supervisor_account": "alvarovans",
            },
        }
    }
    (flight_dir / "flight_roster.json").write_text(json.dumps(roster), encoding="utf-8")
    monitor = tmp_path / "fake_monitor.ps1"
    monitor.write_text(
        "param([switch]$Json)\nWrite-Output $env:FAKE_QUOTA_JSON\n", encoding="ascii"
    )
    gate_path = ROOT / "scripts" / "flight" / "quota_gate.py"
    environment = os.environ.copy()
    environment["CC_USAGE_MONITOR_PS1"] = str(monitor)
    scenarios = (
        (10, 10, 0, "motivo=ok"),
        (91, 10, 0, "motivo=ok"),
        (95, 10, 4, "motivo=freeze"),
        (98, 10, 5, "motivo=hard"),
        (10, 98, 5, "motivo=supervision"),
    )
    for destination, supervisor, expected_rc, expected_reason in scenarios:
        environment["FAKE_QUOTA_JSON"] = json.dumps(
            {
                "accounts": {
                    "brabander": {
                        "block_pct": destination,
                        "stale": False,
                        "block_window": "weekly",
                    },
                    "alvarovans": {
                        "block_pct": supervisor,
                        "stale": False,
                        "block_window": "weekly",
                    },
                }
            }
        )
        result = subprocess.run(
            [
                sys.executable,
                str(gate_path),
                "--target-instance",
                "claudeAgent",
                "--flight-dir",
                str(flight_dir),
            ],
            capture_output=True,
            text=True,
            env=environment,
            check=False,
        )
        assert result.returncode == expected_rc
        assert f"rc={expected_rc}" in result.stdout
        assert expected_reason in result.stdout


def test_quota_gate_norma_avisos():
    """Verify the operational documentation and redirection safety invariant.

    Before: the real gate and stop-notices documentation are present in the repository.
    During: inspect the usage command, rc table, and every documented gate command.
    After: all required rows exist and no gate usage line contains redirection.
    """
    avisos = (
        ROOT / ".agent" / "rules" / "common" / "avisos_parada_vuelo.md"
    ).read_text(encoding="utf-8")
    gate_doc = GATE_PATH.read_text(encoding="utf-8")
    assert "## Gate de cupo por cuenta destino (quota_gate.py)" in avisos
    assert (
        "python scripts/flight/quota_gate.py --target-instance <providerInstanceId> --flight-dir <VUELO>"
        in avisos
    )
    assert "| 0 | OK/RESERVA: pct < 92 |" in avisos
    assert (
        "| 3 | AVISO upstream de quota_tick (pct >= 90): no es veredicto del gate; "
        "el veredicto sale de la cuenta destino (pct < 92 => 0) |"
    ) in avisos
    assert "| 4 | FREEZE: 92 <= pct < 97 |" in avisos
    assert "| 5 | HARD: pct >= 97 (o supervision >= 97) |" in avisos
    assert (
        "| 9 | NO_MEDIDO fail-closed: timeout, rc de subprocess fuera de {0,3,4,5}, "
        "salida sin JSON v2 con accounts, cuenta no resoluble, stale/sin medir, "
        "block_pct no numerico o mapa estricto |"
    ) in avisos
    for line in avisos.splitlines() + gate_doc.splitlines():
        if "quota_gate.py" in line or ("quota_gate" in line and "python " in line):
            assert " > " not in line
    assert "> ruta" not in gate_doc
