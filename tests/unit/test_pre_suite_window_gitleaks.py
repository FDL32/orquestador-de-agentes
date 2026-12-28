"""Main-path tests for the WOT-2026-424a pre-suite gitleaks window gate."""

from pathlib import Path
from types import SimpleNamespace

import pytest
from scripts.flight.verify_user_authorization import Decision

from tests.unit.test_run_pytest_safe_suite_floor_120c import (
    _git_repo,
    _load_runner,
    _prepare,
    _run,
    _write_floor,
    _write_plan,
)


def _corre(  # noqa: C901
    monkeypatch,
    base: Path,
    argv: list[str],
    *,
    decision: Decision | None = None,
    error: Exception | None = None,
    real: bool = False,
    authority: str = "repo_motor",
    floor: object | None = None,
    sin_gate: bool = False,
    disco_lleno: bool = False,
) -> SimpleNamespace:
    """Run the real main path with only the declared gitleaks seams replaced.

    Before: ``base`` is an isolated directory and ``decision`` describes the
        simulated gitleaks result.
    During: prepares the motor/destination topology, runs ``main()`` and counts
        gate, slot, lock and pytest calls.
    After: returns the result, seal, counters, arguments and isolated roots.
    """
    module = _load_runner("run_pytest_safe_424a")
    select_test_runner = module.select_test_runner
    motor = base / "motor"
    head = _git_repo(motor)
    verify_file = motor / "scripts" / "flight" / "verify_user_authorization.py"
    verify_file.parent.mkdir(parents=True, exist_ok=True)
    verify_file.write_text("", encoding="ascii", newline="\n")
    context = _prepare(module, monkeypatch, base, head=head)
    _write_plan(base / "active", authority)
    if floor is not None:
        _write_floor(motor, floor)

    def select_probe(*args, **kwargs):
        """Build the real runner command while forcing its pytest probe true.

        Before: the production selector is saved before test preparation.
        During: delegates with the probe forced to the pytest-present branch.
        After: returns the real selector's command and runner name.
        """
        return select_test_runner(*args, **kwargs, _probe=True)

    monkeypatch.setattr(module, "select_test_runner", select_probe)
    slot_calls: list[object] = []
    real_slot = module.ensure_cross_worktree_slot

    def slot_spy(**kwargs):
        """Count the cross-worktree slot request and delegate to its seam.

        Before: the production slot function is still available.
        During: records each request and calls the prepared test seam.
        After: returns the production seam result unchanged.
        """
        slot_calls.append(kwargs)
        return real_slot(**kwargs)

    monkeypatch.setattr(module, "ensure_cross_worktree_slot", slot_spy)
    calls: list[tuple[Path, str]] = []
    ranges: list[Path] = []
    if not real:
        from scripts.flight import check_presuite, verify_user_authorization

        def range_spy(root):
            """Record the root used to compute the canonical range.

            Before: the runner has selected its delivery root.
            During: records that root and returns the fixed probe range.
            After: callers receive ``RANGO`` and the root is available to assert.
            """
            ranges.append(Path(root))
            return "RANGO"

        def gate_spy(root, value):
            """Record the gate inputs and return or raise its test outcome.

            Before: the range probe has supplied the gate's second argument.
            During: records both arguments and applies the requested outcome.
            After: returns the decision or raises the configured exception.
            """
            calls.append((Path(root), value))
            if error is not None:
                raise error
            return decision

        monkeypatch.setattr(check_presuite, "_range_spec", range_spy)
        monkeypatch.setattr(
            verify_user_authorization, "ticket_window_gitleaks_gate", gate_spy
        )
    if sin_gate:
        monkeypatch.setattr(module, "_pre_suite_gitleaks_gate", lambda args: None)
    if disco_lleno:

        def write_json_full(*args, **kwargs):
            """Raise the simulated filesystem failure while writing the seal.

            Before: the blocking path is about to persist its sentinel.
            During: raises the requested disk-full error from the write seam.
            After: callers must retain the blocking return code and continue.
            """
            raise OSError("disco lleno")

        monkeypatch.setattr(
            module,
            "write_json",
            write_json_full,
        )
    rc, seal, _rows, pytests, locks = _run(
        module,
        monkeypatch,
        context,
        argv,
        nodeids=["tests/test_x.py::test_a"],
    )
    return SimpleNamespace(
        rc=rc,
        seal=seal,
        pytests=pytests,
        slot=len(slot_calls),
        lock=locks,
        llamadas=calls,
        rangos=ranges,
        ordenes=context["stream_calls"],
        motor=motor,
        activo=base / "active",
    )


def test_424a_a01_hallazgos_bloquean_antes_de_pytest(
    tmp_path, monkeypatch, capsys
) -> None:
    """Findings block before pytest and persist the exact pre-suite sentinel.

    Before: the isolated motor reports a gitleaks finding.
    During: runs the canonical main path and reads its persisted seal.
    After: verifies the fail-closed sentinel and no pytest execution.
    """
    r = _corre(
        monkeypatch,
        tmp_path / "base",
        ["--level", "all"],
        decision=Decision(False, "gitleaks-findings", detail="detalle-424a"),
    )
    assert r.rc == 78, f"a-01 rc: {r.rc}"
    assert r.pytests == 0, "a-01 pytest: se lanzo pytest"
    assert r.seal["status"] == "pre_suite_blocked", "a-01 status incorrecto"
    assert r.seal["exit_code"] == 78, "a-01 exit_code incorrecto"
    assert r.seal["level"] == "all", "a-01 level incorrecto"
    assert r.seal["pre_suite"] == {
        "blocked": True,
        "gate": "gitleaks_window",
        "reason": "gitleaks-window: gitleaks-findings",
        "allow_env": False,
    }, "a-01 pre_suite incorrecto"
    assert r.seal["gitleaks_window"] == {
        "reason": "gitleaks-findings",
        "detail": "detalle-424a",
    }, "a-01 gitleaks_window incorrecto"
    assert "suite_preflight" not in r.seal, "a-01 suite_preflight inesperado"
    salida = capsys.readouterr()
    assert "gitleaks-window: gitleaks-findings" in salida.err, (
        "a-01 stderr: falta el motivo"
    )
    assert "detalle-424a" in salida.err, "a-01 stderr: falta el detalle"
    assert "haz commit y relanza" in salida.err, "a-01 stderr: falta el remedio"


@pytest.mark.parametrize("kind", ["limpia", "vacia"], ids=["limpia", "vacia"])
def test_424a_a02_limpia_o_vacia_no_altera_la_suite(
    tmp_path, monkeypatch, kind
) -> None:
    """Clean and empty windows preserve the baseline suite behavior.

    Before: one isolated run is the no-gate baseline.
    During: compares it with a clean or empty gitleaks-window run.
    After: verifies the command, seal and pytest result remain equivalent.
    """
    base = _corre(
        monkeypatch,
        tmp_path / "base",
        ["--level", "all"],
        sin_gate=True,
    )
    gate = _corre(
        monkeypatch,
        tmp_path / "gate",
        ["--level", "all"],
        decision=Decision(
            kind == "limpia",
            "gitleaks-clean" if kind == "limpia" else "gitleaks-empty-range",
        ),
    )
    assert gate.rc == base.rc, f"a-02 rc: {gate.rc}"
    assert base.pytests == 1, "a-02 pytest: la base no se lanzo una vez"
    assert gate.pytests == 1, "a-02 pytest: no se lanzo una vez"

    assert len(gate.ordenes[0]) > 1, "a-02 orden: faltan argumentos"
    gate_order = [
        str(value).replace(str(tmp_path / "gate"), "<T>") for value in gate.ordenes[0]
    ]
    base_order = [
        str(value).replace(str(tmp_path / "base"), "<T>") for value in base.ordenes[0]
    ]
    assert gate_order == base_order, f"a-02 orden: {gate_order} != {base_order}"
    assert gate.seal["status"] == base.seal["status"], "a-02 status divergente"
    assert gate.seal["exit_code"] == base.seal["exit_code"], "a-02 exit_code divergente"
    assert gate.seal["level"] == base.seal["level"], "a-02 level divergente"
    assert gate.seal["tested_commit_sha"] == base.seal["tested_commit_sha"], (
        "a-02 sha divergente"
    )
    assert len(base.llamadas) == 0, "a-02 gate base inesperado"
    assert len(gate.llamadas) == 1, "a-02 gate inesperado"


@pytest.mark.parametrize(
    "motivo",
    [
        "unavailable",
        "version-mismatch",
        "config-missing",
        "config-invalid",
        "range-invalid",
        "failed",
        "excepcion",
    ],
    ids=[
        "unavailable",
        "version-mismatch",
        "config-missing",
        "config-invalid",
        "range-invalid",
        "failed",
        "excepcion",
    ],
)
def test_424a_a03_todo_lo_no_limpio_bloquea(
    tmp_path, monkeypatch, capsys, motivo
) -> None:
    """Every non-clean decision and gate exception blocks fail-closed.

    Before: the selected reason is either a non-clean decision or an exception.
    During: executes the canonical path with that outcome.
    After: verifies the persisted reason and blocked return code.
    """
    error = RuntimeError("roto") if motivo == "excepcion" else None
    decision = None if error else Decision(False, f"gitleaks-{motivo}")
    r = _corre(
        monkeypatch,
        tmp_path / motivo,
        ["--level", "all"],
        decision=decision,
        error=error,
    )
    assert r.rc == 78, f"a-03 rc: {r.rc}"
    assert r.pytests == 0, "a-03 pytest: se lanzo pytest"
    expected = "exception" if error else f"gitleaks-{motivo}"
    assert r.seal["pre_suite"]["reason"] == f"gitleaks-window: {expected}", (
        "a-03 motivo incorrecto"
    )
    assert r.seal["gitleaks_window"] == {
        "reason": expected,
        "detail": "RuntimeError: roto" if error else "",
    }, "a-03 detalle incorrecto"
    salida = capsys.readouterr()
    assert f"gitleaks-window: {expected}" in salida.err, "a-03 stderr: falta el motivo"
    if motivo == "excepcion":
        assert "RuntimeError: roto" in salida.err, "a-03 stderr: falta la excepcion"


def test_424a_a03_sin_origin_con_el_gate_de_verdad(
    tmp_path, monkeypatch, capsys
) -> None:
    """A toy motor without origin fails closed through the real gate.

    Before: the toy motor has no origin reference for its delivery window.
    During: invokes the actual authorization gate through main.
    After: verifies range-invalid blocks before pytest.
    """
    r = _corre(monkeypatch, tmp_path / "real", ["--level", "all"], real=True)
    assert r.rc == 78, f"a-03 rc: {r.rc}"
    assert r.pytests == 0, "a-03 pytest: se lanzo pytest"
    assert r.seal["gitleaks_window"]["reason"] == "gitleaks-range-invalid", (
        "a-03 motivo real incorrecto"
    )
    assert r.seal["pre_suite"]["reason"] == "gitleaks-window: gitleaks-range-invalid", (
        "a-03 sello: motivo incorrecto"
    )
    salida = capsys.readouterr()
    assert "git fetch origin" in salida.err, "a-03 stderr: falta git fetch origin"


def test_424a_a04_gate_rango_y_raiz_de_entrega(tmp_path, monkeypatch) -> None:
    """The gate receives the delivery root and the canonical range.

    Before: the motor and active destination roots are distinct.
    During: records the range and gitleaks gate arguments.
    After: verifies both use the motor delivery root and canonical range.
    """
    r = _corre(
        monkeypatch,
        tmp_path / "paths",
        ["--level", "all"],
        decision=Decision(True, "gitleaks-clean"),
    )
    assert r.llamadas == [(r.motor, "RANGO")], f"a-04 llamadas: {r.llamadas}"
    assert r.rangos == [r.motor], "a-04 rango incorrecto"
    assert r.motor != r.activo, "a-04 raiz no separada"


@pytest.mark.parametrize(
    "argv",
    [
        ["--level", "all", "--dry-run"],
        ["--level", "all", "--status"],
        ["--level", "all", "--cleanup-only"],
        ["--level", "all", "--", "tests/unit/x.py"],
        ["--level", "unit", "--", "tests/unit/x.py"],
    ],
    ids=["dry-run", "status", "cleanup-only", "focal", "unit"],
)
def test_424a_a05_lo_no_canonico_no_paga_el_gate(tmp_path, monkeypatch, argv) -> None:
    """Non-canonical invocations never call the gitleaks gate.

    Before: argv selects a dry-run, status, cleanup, focal or unit path.
    During: runs main with a blocked decision that must remain unused.
    After: verifies no gitleaks call and the expected execution count.
    """
    r = _corre(
        monkeypatch,
        tmp_path / "noncanonical",
        argv,
        decision=Decision(False, "gitleaks-findings"),
    )
    assert len(r.llamadas) == 0, f"a-05 llamadas: {len(r.llamadas)}"
    assert r.rc == 0, "a-05 rc inesperado"
    assert r.pytests == (
        0 if argv[-1] in {"--dry-run", "--status", "--cleanup-only"} else 1
    ), "a-05 pytest inesperado"


@pytest.mark.parametrize(
    "kind,decision",
    [
        ("bloqueada", Decision(False, "gitleaks-findings")),
        ("limpia", Decision(True, "gitleaks-clean")),
    ],
    ids=["bloqueada", "limpia"],
)
def test_424a_b01_bloqueo_sin_tomar_cerrojos(
    tmp_path, monkeypatch, kind, decision
) -> None:
    """A blocked window returns before either shared lock is acquired.

    Before: the selected case is blocked or clean in an isolated motor.
    During: records slot and lock seam calls around the pre-suite gate.
    After: verifies blocked and control paths have the expected lock counts.
    """
    r = _corre(
        monkeypatch,
        tmp_path / kind,
        ["--level", "all"],
        decision=decision,
    )
    esperado = (0, 0) if kind == "bloqueada" else (1, 1)
    assert (r.slot, r.lock) == esperado, f"b-01 cerrojos: {(r.slot, r.lock)}"
    assert r.rc == (78 if kind == "bloqueada" else 0), "b-01 rc inesperado"
    assert r.pytests == (0 if kind == "bloqueada" else 1), "b-01 pytest inesperado"


def test_424a_f01_un_destino_no_aplica(tmp_path, monkeypatch, capsys) -> None:
    """Destination delivery omits the motor-only gate and proceeds.

    Before: delivery authority points at a destination root.
    During: runs the canonical path with a gate that would fail if called.
    After: verifies the destination proceeds and pytest runs once.
    """
    r = _corre(
        monkeypatch,
        tmp_path / "destination",
        ["--level", "all"],
        authority="repo_destino",
        error=RuntimeError("no debe llamarse"),
    )
    from scripts.flight import check_presuite

    assert len(r.llamadas) == 0, f"f-01 llamadas: {len(r.llamadas)}"
    assert r.rc == 0, "f-01 rc inesperado"
    assert r.pytests == 1, "f-01 pytest inesperado"
    assert "PS1" in check_presuite.STEP_NAMES, "f-01 PS1"
    salida = capsys.readouterr()
    assert "no aplica (no es motor)" in salida.out, "f-01 stdout: falta no aplica"


def test_424a_e01_sello_que_no_se_puede_escribir(tmp_path, monkeypatch, capsys) -> None:
    """An unwritable blocking seal keeps the fail-closed return code.

    Before: the gitleaks decision blocks and seal writing raises OSError.
    During: runs the real pre-suite blocking path.
    After: verifies rc 78, no pytest and no seal object.
    """
    r = _corre(
        monkeypatch,
        tmp_path / "full",
        ["--level", "all"],
        decision=Decision(False, "gitleaks-findings"),
        disco_lleno=True,
    )
    assert r.rc == 78, f"e-01 rc: {r.rc}"
    assert r.pytests == 0, "e-01 pytest inesperado"
    assert r.seal is None, "e-01 seal inesperado"
    salida = capsys.readouterr()
    assert "AVISO: no se pudo escribir el bloqueo: disco lleno" in salida.out, (
        "e-01 stdout: falta aviso de disco lleno"
    )


def test_424a_m01_va_delante_del_minimo(tmp_path, monkeypatch) -> None:
    """The gitleaks gate runs before an invalid suite-floor declaration.

    Before: the suite-floor file is malformed and gitleaks reports findings.
    During: runs the canonical path in its production ordering.
    After: verifies gitleaks is the first blocking reason.
    """
    r = _corre(
        monkeypatch,
        tmp_path / "floor",
        ["--level", "all"],
        decision=Decision(False, "gitleaks-findings"),
        floor="{",
    )
    motivo = r.seal["pre_suite"]["reason"]
    assert motivo == "gitleaks-window: gitleaks-findings", f"m-01 motivo: {motivo}"
    assert r.rc == 78, "m-01 rc inesperado"
    assert r.pytests == 0, "m-01 pytest inesperado"
