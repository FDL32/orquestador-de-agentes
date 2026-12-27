"""WOT-2026-069g -- telemetria de coste y interprete del motor.

Cubre lo adjudicado por el bucle 1->3 lentes (PROP-SUITE-2026-09-14, seccion ADJUDICACION):

- I1: el registro de `run_history.jsonl` nombra `started_at` e
  `interpreter_kind` (whitelist deliberada en `append_run_history`, no un
  None heredado: la premisa v1 del dossier era FALSA y las 3 lentes lo
  cazaron -- `duration_s` ya se grababa). La ETA se deriva por el maximo
  reciente de `duration_s` de corridas comparables (level + args_mode), funcion
  pura, y avisa si supera el plazo configurable.
- I2: el caso motor de `resolve_test_interpreter` prefiere el `.venv` del
  propio repo CUANDO el probe de pytest pasa; si no, cae a `sys.executable`
  CON el WARN de WOT-2026-041h intacto (rechazo ruidoso, nunca silencio).

No cubre (fuera de contrato, admitido por consenso de lentes): paralelizar
`--level all` (deuda `WOT-2026-069h` con protocolo de adopcion serial-vs-paralelo).
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest


sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import run_pytest_safe as rps
from runtime import project_root as project_root_runtime


# Sello de contrato: estos tests son ROJOS antes de tocar produccion (D2 del
# contrato T-069G-001; registro de rc en execution_log.md).


@pytest.fixture
def hist_file(tmp_path, monkeypatch):
    path = tmp_path / "run_history.jsonl"
    monkeypatch.setattr(rps, "RUN_HISTORY_JSONL", path)
    return path


def _summary(**overrides):
    base = {
        "started_at": "2026-09-14T21:43:12+00:00",
        "finished_at": "2026-09-14T22:48:04+00:00",
        "level": "all",
        "args_mode": "default_discovery",
        "status": "finished",
        "exit_code": 0,
        "passed": 6542,
        "skipped": 50,
        "failed_count": 0,
        "errors": 0,
        "duration_s": 3885.74,
        "top_slowest": [],
        "tested_commit_sha": "f3a36da0b22e9ecd4160756633018e48a3064eee",
        "interpreter_kind": "venv",
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# I1 -- registro y ETA
# ---------------------------------------------------------------------------


def test_i1_registro_nombre_started_e_interpreter(hist_file):
    rps.append_run_history(_summary())
    row = hist_file.read_text(encoding="utf-8").strip()
    assert '"started_at": "2026-09-14T21:43:12+00:00"' in row
    assert '"interpreter_kind": "venv"' in row
    assert '"duration_s": 3885.74' in row  # control anti-sobre-correccion


def test_i1_eta_techo_reciente_corridas_comparables(tmp_path):
    hist = tmp_path / "run_history.jsonl"
    rows = [
        # Historico comparable creciente: el techo de las 3 ultimas es 300s;
        # la mediana de todo el historico seria 180s.
        '{"level": "all", "args_mode": "default_discovery", "status": "finished", '
        '"duration_s": 60.0}',
        '{"level": "all", "args_mode": "default_discovery", "status": "finished", '
        '"duration_s": 120.0}',
        '{"level": "all", "args_mode": "default_discovery", "status": "finished", '
        '"duration_s": 180.0}',
        '{"level": "all", "args_mode": "default_discovery", "status": "finished", '
        '"duration_s": 240.0}',
        '{"level": "all", "args_mode": "default_discovery", "status": "finished", '
        '"duration_s": 300.0}',
        # NO comparables: otro level / row sin duracion / crash
        '{"level": "unit", "args_mode": "default_discovery", "status": "finished", '
        '"duration_s": 1.0}',
        '{"level": "all", "args_mode": "default_discovery", "status": "crashed"}',
        '{"level": "all", "args_mode": "explicit"}',
    ]
    hist.write_text("\n".join(rows) + "\n", encoding="utf-8")
    note = rps.suite_eta_note(hist, level="all", args_mode="default_discovery")
    assert "ETA estimada ~5.0 min" in note  # techo reciente (300s), no mediana total
    assert "3 corrida" in note  # denominador: ventana reciente


def test_i1_eta_filters_mixed_interpreters_when_kind_is_known(tmp_path):
    hist = tmp_path / "run_history.jsonl"
    rows = [
        *[
            '{"level": "all", "args_mode": "default_discovery", '
            '"status": "finished", "duration_s": 60.0, '
            '"interpreter_kind": "venv-local"}'
        ]
        * 3,
        *[
            '{"level": "all", "args_mode": "default_discovery", '
            '"status": "finished", "duration_s": 300.0, '
            '"interpreter_kind": "system-python"}'
        ]
        * 3,
    ]
    hist.write_text("\n".join(rows) + "\n", encoding="utf-8")

    note = rps.suite_eta_note(
        hist,
        level="all",
        args_mode="default_discovery",
        interpreter_kind="venv-local",
    )

    assert "ETA estimada ~1.0 min" in note
    assert "3 corrida" in note


def test_i1_eta_declares_resolved_root_and_denominator(tmp_path):
    hist = tmp_path / "run_history.jsonl"
    rows = [
        '{"level": "all", "args_mode": "default_discovery", '
        '"status": "finished", "duration_s": 60.0}'
    ]
    hist.write_text("\n".join(rows) + "\n", encoding="utf-8")

    note = rps.suite_eta_note(hist, level="all", args_mode="default_discovery")

    assert f"RAIZ RESUELTA: {tmp_path.resolve()}" in note
    assert "1 corrida(s) comparable(s)" in note


def test_i1_lazy_history_uses_agent_project_root(tmp_path, monkeypatch):
    root = tmp_path / "project-root"
    history = root / ".agent" / "runtime" / "pytest-safe" / "run_history.jsonl"
    history.parent.mkdir(parents=True)
    history.write_text(
        '{"level": "all", "args_mode": "default_discovery", '
        '"status": "finished", "duration_s": 60.0}\n',
        encoding="utf-8",
    )
    original_root = rps.os.environ.get("AGENT_PROJECT_ROOT")
    monkeypatch.setenv("AGENT_PROJECT_ROOT", str(root))
    # importlib.reload exige que sys.modules["run_pytest_safe"] sea ESTE objeto;
    # otros ficheros de test (test_run_pytest_safe.py::load_runner_module) lo
    # sustituyen por una instancia propia y, ejecutado despues de ellos, el
    # reload fallaba con "module run_pytest_safe not in sys.modules".
    monkeypatch.setitem(sys.modules, rps.__name__, rps)
    try:
        importlib.reload(rps)
        assert Path(rps.RUN_HISTORY_JSONL.resolve()) == history.resolve()
        note = rps.suite_eta_note(
            rps.RUN_HISTORY_JSONL,
            level="all",
            args_mode="default_discovery",
        )
        assert f"RAIZ RESUELTA: {root.resolve()}" in note
        assert "1 corrida(s) comparable(s)" in note
    finally:
        project_root_runtime.clear_cache()
        if original_root is None:
            monkeypatch.delenv("AGENT_PROJECT_ROOT", raising=False)
        else:
            monkeypatch.setenv("AGENT_PROJECT_ROOT", original_root)
        importlib.reload(rps)

    assert rps._PROJECT_ROOT.resolve() == rps._PROJECT_ROOT_BOOTSTRAP.resolve()


def test_i1_eta_aviso_plazo_configurable_y_fail_open(tmp_path, monkeypatch):
    hist = tmp_path / "run_history.jsonl"
    hist.write_text(
        '{"level": "unit", "args_mode": "explicit_args", "status": "finished", '
        '"duration_s": 90.0}\n',
        encoding="utf-8",
    )
    monkeypatch.setenv(rps.SUITE_ETA_DEADLINE_ENV, "2")
    below = rps.suite_eta_note(hist, level="unit", args_mode="explicit_args")
    assert "AVISO: ETA supera el plazo configurado" not in below

    hist.write_text(
        '{"level": "unit", "args_mode": "explicit_args", "status": "finished", '
        '"duration_s": 121.0}\n',
        encoding="utf-8",
    )
    above = rps.suite_eta_note(hist, level="unit", args_mode="explicit_args")
    assert "AVISO: ETA supera el plazo configurado" in above
    assert "lanzar el proceso desprendido" in above


def test_i1_eta_aviso_diagnostico_no_altera_exit_code(tmp_path, monkeypatch, capsys):
    hist = tmp_path / "run_history.jsonl"
    agent_dir = tmp_path / ".agent"
    runtime_dir = agent_dir / "runtime" / "pytest-safe"
    runtime_dir.mkdir(parents=True)
    hist.write_text(
        '{"level": "unit", "args_mode": "explicit_args", "status": "finished", '
        '"duration_s": 121.0}\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(rps, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(rps, "_PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(rps, "_AGENT_DIR", agent_dir)
    monkeypatch.setattr(rps, "AGENT_DIR", agent_dir)
    monkeypatch.setattr(rps, "RUNTIME_DIR", runtime_dir)
    monkeypatch.setattr(rps, "RUN_HISTORY_JSONL", hist)
    monkeypatch.setattr(rps, "LAST_RUN_JSON", tmp_path / "last-run.json")
    monkeypatch.setattr(rps, "LAST_RUN_LOG", runtime_dir / "last-run.log")
    monkeypatch.setenv(rps.SUITE_ETA_DEADLINE_ENV, "2")
    monkeypatch.setattr(
        sys,
        "argv",
        ["run_pytest_safe.py", "--level", "unit", "--dry-run", "--", "tests"],
    )
    monkeypatch.setattr(rps, "_abort_on_mismatch", lambda: None)
    monkeypatch.setattr(
        rps, "cleanup_known_temp_dirs", lambda: {"removed": [], "failed": []}
    )
    monkeypatch.setattr(rps, "_reconcile_dead_run", lambda: None)
    cross_lock = SimpleNamespace(
        acquired=True,
        holder=None,
        relevo_holder=None,
        forced_relevo_override=None,
    )
    monkeypatch.setattr(
        rps, "ensure_cross_worktree_slot", lambda **_kwargs: (None, cross_lock)
    )
    monkeypatch.setattr(rps, "acquire_lock", lambda **_kwargs: {})
    monkeypatch.setattr(rps, "make_run_dir", lambda: tmp_path / "run")
    monkeypatch.setattr(
        rps,
        "apply_focal_selection",
        lambda pytest_args, select_from_diff: (list(pytest_args), "test"),
    )
    monkeypatch.setattr(rps, "resolve_test_interpreter", lambda: sys.executable)
    monkeypatch.setattr(
        rps,
        "select_test_runner",
        lambda *_args, **_kwargs: ([sys.executable, "-m", "pytest"], "pytest"),
    )
    monkeypatch.setattr(rps, "_delivery_repo_root", lambda: tmp_path)
    monkeypatch.setattr(rps, "_delivery_head_sha", lambda: "base-sha")
    monkeypatch.setattr(
        rps,
        "_invariant_capture_state",
        lambda *_args, **_kwargs: SimpleNamespace(
            head="base-sha", status="", head_reflog_len=0
        ),
    )
    monkeypatch.setattr(
        rps, "resolve_delivery_authority", lambda: ("repo_motor", "test")
    )
    monkeypatch.setattr(rps, "_collect_environment", lambda: {})
    monkeypatch.setattr(rps, "_apply_sleep_preflight", lambda *_args: None)
    monkeypatch.setattr(rps, "write_json", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(rps, "_emit_env_preflight", lambda *_args: None)
    monkeypatch.setattr(rps, "_start_clock_gap_monitor", lambda *_args: None)
    monkeypatch.setattr(rps, "emit_suite_preflight_report", lambda: {})
    monkeypatch.setattr(rps, "emit_suite_regression_report", lambda: {})
    monkeypatch.setattr(rps, "release_lock", lambda: None)
    monkeypatch.setattr(rps, "release_cross_worktree_lock", lambda: None)

    assert rps.main() == 0
    assert "AVISO: ETA supera el plazo configurado" in capsys.readouterr().err


def test_i1_eta_sin_historico_dice_sin_historico(tmp_path):
    hist = tmp_path / "run_history.jsonl"
    hist.write_text('{"level": "unit", "duration_s": 2.0}\n', encoding="utf-8")
    note = rps.suite_eta_note(hist, level="all", args_mode="default_discovery")
    assert "sin historico comparable" in note


def test_i1_eta_fall_open_file_inexistente(tmp_path):
    note = rps.suite_eta_note(
        tmp_path / "no-existe.jsonl", level="all", args_mode="default_discovery"
    )
    assert "sin historico comparable" in note


def test_i1_eta_fall_open_json_corrupto(tmp_path):
    hist = tmp_path / "run_history.jsonl"
    hist.write_text('{"level": "unit",\n', encoding="utf-8")
    note = rps.suite_eta_note(hist, level="all", args_mode="default_discovery")
    assert "sin historico comparable" in note


# ---------------------------------------------------------------------------
# I2 -- interprete del motor
# ---------------------------------------------------------------------------


@pytest.fixture
def motor_layout(tmp_path, monkeypatch):
    motor = tmp_path / "motor"
    motor.mkdir()
    monkeypatch.setattr(rps, "_PROJECT_ROOT", motor)
    monkeypatch.setattr(rps, "_PROJECT_ROOT_BOOTSTRAP", motor)
    venv = tmp_path / "venv-py"
    return motor, venv


def test_i2_motor_prefiere_su_venv_cuando_probe_pasa(motor_layout, monkeypatch):
    motor, venv = motor_layout
    monkeypatch.setattr(
        rps, "_venv_python", lambda root: venv if root == motor else None
    )
    monkeypatch.setattr(
        rps,
        "probe_pytest_state",
        lambda interp: rps.PytestProbe(
            "presente" if interp == str(venv) else "ausente", "ok", None
        ),
    )
    monkeypatch.setattr(sys, "executable", "system-python")
    assert rps.resolve_test_interpreter() == str(venv)


def test_i2_motor_rechaza_venv_sin_pytest_y_avisa_ruinosamente(
    motor_layout, monkeypatch, capsys
):
    motor, venv = motor_layout
    monkeypatch.setattr(
        rps, "_venv_python", lambda root: venv if root == motor else None
    )
    monkeypatch.setattr(
        rps,
        "probe_pytest_state",
        lambda interp: rps.PytestProbe("ausente", "ok", None),
    )
    monkeypatch.setattr(sys, "executable", str(Path(sys.executable).resolve()))
    picked = rps.resolve_test_interpreter()
    assert Path(picked).resolve() == Path(sys.executable).resolve()
    # WOT-2026-041h intacto: el rechazo del candidato NUNCA es silencio.
    assert "[WARN]" in capsys.readouterr().err


def test_i2_motor_sin_venv_comportamiento_legado(motor_layout, monkeypatch, capsys):
    _motor, _venv = motor_layout
    monkeypatch.setattr(rps, "_venv_python", lambda root: None)
    monkeypatch.setattr(
        rps,
        "probe_pytest_state",
        lambda interp: rps.PytestProbe("ausente", "ok", None),
    )
    monkeypatch.setattr(sys, "executable", "system-python")
    assert rps.resolve_test_interpreter() == "system-python"
    # sin .venv no hay candidato que rechazar -> ni WARN ni crash (legado)
    assert "[WARN]" not in capsys.readouterr().err


@pytest.mark.parametrize(
    "kind",
    ["tope", "ausente", "no_arranca", "rc"],
    ids=["tope", "ausente", "no_arranca", "rc"],
)
def test_199b_b07_venv_segun_la_comprobacion(
    motor_layout, monkeypatch, capsys, kind
) -> None:
    """WOT-2026-199b b-07: the motor venv follows the probe classification.

    Before: a motor layout exposes a candidate venv and a system interpreter.
    During: simulate each probe outcome, including the timeout retry.
    After: timeout keeps the venv; other unconfirmed outcomes warn and fall back.
    """
    motor, venv = motor_layout
    monkeypatch.setattr(
        rps, "_venv_python", lambda root: venv if root == motor else None
    )
    monkeypatch.setattr(sys, "executable", "system-python")
    calls = 0

    def fake_run(*args, **kwargs):
        nonlocal calls
        calls += 1
        if kind == "tope":
            raise rps.subprocess.TimeoutExpired(args[0], kwargs["timeout"])
        if kind == "ausente":
            return rps.subprocess.CompletedProcess(
                args[0], rps.PYTEST_PROBE_MISSING_RC, b"", b""
            )
        if kind == "no_arranca":
            raise OSError("no arranca 199b")
        return rps.subprocess.CompletedProcess(args[0], 1, b"", b"roto 199b")

    monkeypatch.setattr(rps.subprocess, "run", fake_run)
    picked = rps.resolve_test_interpreter()

    if kind == "tope":
        assert picked == str(venv)
        assert calls == 2
        assert "[WARN]" not in capsys.readouterr().err
    else:
        assert picked == "system-python"
        assert calls == 1
        assert "[WARN]" in capsys.readouterr().err


def test_i2_clasificador_kind_de_interprete(motor_layout):
    motor, _venv = motor_layout
    fake_venv = motor / ".venv" / "Scripts" / "python.exe"
    fake_venv.parent.mkdir(parents=True)
    fake_venv.touch()
    assert rps.classify_interpreter_kind(str(fake_venv), motor) == "venv-local"
    assert rps.classify_interpreter_kind(sys.executable, motor) != "venv-local"
