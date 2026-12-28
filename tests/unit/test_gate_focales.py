"""Acceptance tests for the read-only WOT-2026-428f focal listing gate."""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
from pathlib import Path

import pytest


PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT))

from scripts import run_pytest_safe as runner  # noqa: E402
from scripts.flight import (  # noqa: E402
    gate_focales as gf,
    integrate_ticket as it,
    suite_preflight as sp,
    verify_user_authorization as vua,
)

from tests.unit.test_integrate_ticket import (  # noqa: E402
    TICKET,
    _commit,
    _git,
    _non_ff_world,
    _write_family_evidence,
)


_RUNNER_COORDINATION_GLOBALS = (
    "PROJECT_ROOT",
    "CROSS_WORKTREE_LOCK_FILE",
    "CROSS_WORKTREE_LOCK_DIR",
    "RELEVO_LOCK_FILE",
    "RELEVO_SUITE_MUTEX",
    "CROSS_WORKTREE_ADMISSION_JSONL",
)


@pytest.fixture(autouse=True)
def _isolate_runner_coordination(tmp_path, monkeypatch):
    """Keep every gate test away from real pytest coordination files."""
    isolated = tmp_path / "turno-aislado"
    isolated.mkdir(parents=True, exist_ok=True)
    values = {
        "PROJECT_ROOT": isolated,
        "CROSS_WORKTREE_LOCK_FILE": isolated / "pytest-canonical.lock",
        "CROSS_WORKTREE_LOCK_DIR": isolated,
        "RELEVO_LOCK_FILE": isolated / "relevo.lock",
        "RELEVO_SUITE_MUTEX": isolated / "relevo_suite.mutex",
        "CROSS_WORKTREE_ADMISSION_JSONL": isolated / "admission.jsonl",
    }
    for name in _RUNNER_COORDINATION_GLOBALS:
        monkeypatch.setattr(runner, name, values[name])


@pytest.fixture(autouse=True)
def _stub_ticket_gitleaks(monkeypatch):
    """Keep gate tests independent of the installed Gitleaks binary."""
    monkeypatch.setattr(
        it,
        "ticket_window_gitleaks_gate",
        lambda *_args, **_kwargs: vua.Decision(True, "gitleaks-clean"),
        raising=False,
    )


@pytest.fixture(autouse=True)
def _short_tempdir_for_resultant_tree_checkout(monkeypatch):
    """Use a short real temporary root for the resultant checkout contract."""
    from tests.conftest import REAL_SYSTEM_TEMP

    real_temp = str(REAL_SYSTEM_TEMP)
    monkeypatch.setattr(tempfile, "tempdir", real_temp)
    monkeypatch.setenv("TEMP", real_temp)
    monkeypatch.setenv("TMP", real_temp)
    monkeypatch.setenv("TMPDIR", real_temp)


def _install_motor_code(motor: Path) -> None:
    """Install untracked copies of the two production modules in a toy motor."""
    target = motor / "scripts" / "flight"
    target.mkdir(parents=True, exist_ok=True)
    for module in (sp, it):
        shutil.copyfile(Path(module.__file__), target / Path(module.__file__).name)


def _run(world, capsys, *extra: str) -> tuple[int, str, str]:
    """Run the listing entry point and return rc, stdout and stderr."""
    capsys.readouterr()
    rc = gf.main(["--motor-root", str(world.motor), "--candidate", world.tip, *extra])
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


def _refresh_tip(world) -> None:
    """Refresh the candidate tip and its family evidence after a fixture commit."""
    world.tip = _git(world.cand, "rev-parse", "HEAD")
    _write_family_evidence(
        world.destino,
        world.tip,
        [("nan_api", "deepseek-v4-flash"), ("kilo", "nan/glm5.3-flash")],
    )


def _worktrees(repo: Path) -> list[str]:
    """Return the worktree paths reported by Git porcelain output."""
    return [
        line.removeprefix("worktree ")
        for line in _git(repo, "worktree", "list", "--porcelain").splitlines()
        if line.startswith("worktree ")
    ]


def _focal_world(tmp_path: Path, *, cherry_pick: bool):
    """Build the divergent fixture used to verify resultant-tree focal order."""
    world = _non_ff_world(
        tmp_path,
        extra_base_files={
            "lib/calc.py": "def doble(x):\n    return x * 2\n",
            "lib/viejo.py": "V = 1\n",
            "tests/unit/test_calc_user_428f.py": "from lib.calc import doble\n\n\ndef test_doble():\n    assert doble(2) == 4\n",
            "tests/unit/test_viejo_user_428f.py": "def test_viejo():\n    import lib.viejo\n\n    assert lib.viejo.V == 1\n",
            "tests/unit/test_changed_428f.py": "def test_uno():\n    assert True\n",
            "tests/unit/test_lejos_428f.py": "def test_lejos():\n    assert True\n",
        },
    )
    _commit(
        world.cand,
        "lib/calc.py",
        "def doble(x):\n    return x * 2\n\n# cambio\n",
        f"{TICKET}: toca calc",
    )
    _commit(
        world.cand,
        "tests/unit/test_changed_428f.py",
        "def test_uno():\n    assert True\n\ndef test_dos():\n    assert True\n",
        f"{TICKET}: anade test",
    )
    _git(world.cand, "rm", "lib/viejo.py")
    _git(world.cand, "commit", "-q", "-m", f"{TICKET}: elimina viejo")
    _refresh_tip(world)
    if cherry_pick:
        _commit(
            world.motor,
            "tests/unit/test_vuelo_428f.py",
            "from lib.calc import doble\n\n\ndef test_vuelo():\n    assert doble(1) == 2\n",
            "vuelo: test adicional",
        )
    _install_motor_code(world.motor)
    return world


@pytest.mark.parametrize("ff", [True, False], ids=["ff", "cherry-pick"])
def test_428f_list_is_the_one_the_gate_runs(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    ff: bool,
) -> None:
    """Before: derive a resultant-tree list; During: integrate with a spy; After: lists match."""
    world = _focal_world(tmp_path, cherry_pick=not ff)
    extra = ["--json", *([] if ff else ["--cherry-pick"])]
    rc, out, _ = _run(world, capsys, *extra)
    payload = json.loads(out)
    expected = [
        "tests/unit/test_changed_428f.py::test_dos",
        "tests/unit/test_changed_428f.py::test_uno",
        "tests/unit/test_calc_user_428f.py::test_doble",
        "tests/unit/test_viejo_user_428f.py::test_viejo",
    ]
    if not ff:
        expected.append("tests/unit/test_vuelo_428f.py::test_vuelo")
    assert rc == 0
    assert payload["candidates"] == expected
    assert payload["m"] == _git(world.motor, "rev-parse", "HEAD")
    assert payload["candidate"] == world.tip
    assert payload["mode"] == ("integrate" if ff else "cherry-pick")
    assert payload["status"] == "derived"

    calls: list[list[str]] = []
    monkeypatch.setattr(
        sp,
        "_run_candidates",
        lambda _root, candidates, **_kwargs: (
            calls.append(list(candidates)) or {"status": "green", "first_red": None}
        ),
    )
    integrated_rc, _ = it.integrate(
        TICKET,
        "candidate",
        world.destino,
        world.motor,
        cherry_pick=not ff,
    )
    assert integrated_rc == 0
    assert calls == [expected]


@pytest.mark.parametrize("ff", [True, False], ids=["ff", "cherry-pick"])
def test_428f_listing_runs_nothing_and_leaves_the_motor_alone(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    ff: bool,
) -> None:
    """Before: snapshot the motor; During: list with exploding runners; After: snapshot is unchanged."""
    world = _focal_world(tmp_path, cherry_pick=not ff)
    before = tuple(
        _git(world.motor, *args)
        for args in (
            ("rev-parse", "HEAD"),
            ("symbolic-ref", "HEAD"),
            ("ls-files", "-s"),
            ("status", "--porcelain"),
            ("for-each-ref",),
        )
    )
    monkeypatch.setattr(
        sp,
        "_run_candidates",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("run")),
    )
    monkeypatch.setattr(
        it,
        "_pytest_turn",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("turn")),
    )
    extra = ["--json", *([] if ff else ["--cherry-pick"])]
    rc, _, _ = _run(world, capsys, *extra)
    after = tuple(
        _git(world.motor, *args)
        for args in (
            ("rev-parse", "HEAD"),
            ("symbolic-ref", "HEAD"),
            ("ls-files", "-s"),
            ("status", "--porcelain"),
            ("for-each-ref",),
        )
    )
    assert rc == 0
    assert before == after


@pytest.mark.parametrize("kind", ["lista", "conflicto", "excepcion"])
def test_428f_no_worktree_is_left(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    kind: str,
) -> None:
    """Before: prepare success, conflict and exception; During: list; After: no temporary worktree remains."""
    if kind == "lista":
        world = _focal_world(tmp_path, cherry_pick=False)
        extra = ["--json"]
    elif kind == "conflicto":
        world = _non_ff_world(
            tmp_path,
            candidate_change=("src/conflict.py", "candidate\n", f"{TICKET}: candidate"),
            flight_change=("src/conflict.py", "flight\n", "vuelo: conflict"),
        )
        _install_motor_code(world.motor)
        extra = ["--cherry-pick", "--json"]
    else:
        world = _focal_world(tmp_path, cherry_pick=False)
        _install_motor_code(world.motor)
        monkeypatch.setattr(
            sp,
            "derive_ticket_focales",
            lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("deriva")),
        )
        extra = ["--json"]
    before = _worktrees(world.motor)
    paths: list[Path] = []
    real_checkout = it._resultant_tree_checkout

    def spy(*args, **kwargs):
        result = real_checkout(*args, **kwargs)
        if result[0] is not None:
            paths.append(result[0])
        return result

    monkeypatch.setattr(it, "_resultant_tree_checkout", spy)
    rc, _, _ = _run(world, capsys, *extra)
    assert rc == {"lista": 0, "conflicto": 1, "excepcion": 2}[kind]
    assert _worktrees(world.motor) == before
    assert all(not path.exists() for path in paths)
    assert len(paths) == {"lista": 1, "conflicto": 0, "excepcion": 1}[kind]


@pytest.mark.parametrize("kind", ["lista", "excepcion"])
def test_428f_removal_warning_is_painted(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    kind: str,
) -> None:
    """Before: removal returns a warning; During: list JSON; After: warning is stderr-only."""
    world = _focal_world(tmp_path, cherry_pick=False)
    if kind == "excepcion":
        monkeypatch.setattr(
            sp,
            "derive_ticket_focales",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("deriva")),
        )
    real_remove = it._remove_resultant_tree
    monkeypatch.setattr(
        it,
        "_remove_resultant_tree",
        lambda motor, tree: [
            *real_remove(motor, tree),
            "AVISO checkout temporal no retirado: juguete",
        ],
    )
    rc, out, err = _run(world, capsys, "--json")
    assert rc == (0 if kind == "lista" else 2)
    if kind == "lista":
        json.loads(out)
    else:
        assert out == ""
        assert err.startswith("NO VERIFICABLE")
    assert "AVISO checkout temporal no retirado: juguete" in err
    assert "AVISO checkout temporal no retirado: juguete" not in out


def test_428f_inherited_red_blocks_the_integration(tmp_path: Path) -> None:
    """Before: a changed inherited test is red; During: integrate through its gate; After: HEAD is unchanged."""
    world = _non_ff_world(
        tmp_path,
        candidate_change=(
            "tests/unit/test_hereda_428f.py",
            "class TestBase:\n    VALOR = 1\n\n    def test_valor(self):\n        assert self.VALOR == 1\n\n\nclass TestHija(TestBase):\n    VALOR = 2\n",
            f"{TICKET}: herencia roja",
        ),
    )
    head = _git(world.motor, "rev-parse", "HEAD")
    rc, lines = it.integrate(TICKET, "candidate", world.destino, world.motor)
    assert rc == 1
    assert any("FAIL focal derivado en rojo" in line for line in lines)
    assert any("tests/unit/test_hereda_428f.py" in line for line in lines)
    assert _git(world.motor, "rev-parse", "HEAD") == head
    assert not (world.destino / it.RECEIPTS_REL).exists()


def test_428f_text_output(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Before: one alias test changes; During: render text and focal decisions; After: exact lines appear."""
    world = _non_ff_world(
        tmp_path,
        candidate_change=(
            "tests/unit/test_alias_428f.py",
            "def test_a():\n    assert True\n\n\ntest_b = test_a\n",
            f"{TICKET}: alias",
        ),
    )
    _install_motor_code(world.motor)
    rc, out, _ = _run(
        world,
        capsys,
        "--focal",
        "tests/unit/test_alias_428f.py",
        "tests/unit/test_nada.py",
    )
    head = _git(world.motor, "rev-parse", "HEAD")
    expected = "\n".join(
        [
            f"M {head} CANDIDATO {world.tip} MODO integrate",
            "tests/unit/test_alias_428f.py ENTERO",
            "ALIAS REPETIDO tests/unit/test_alias_428f.py: test_b = test_a",
            "TOTAL 1 focales en 1 ficheros",
            "SOLTAR tests/unit/test_alias_428f.py",
            "CONSERVAR tests/unit/test_nada.py",
        ]
    )
    assert rc == 0
    assert out == expected + "\n"


def test_428f_zero_focales_is_said(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Before: only documentation changes; During: list text and JSON; After: empty is explicit."""
    world = _non_ff_world(
        tmp_path,
        candidate_change=("docs/fuente_nueva.md", "nuevo\n", f"{TICKET}: docs"),
    )
    _install_motor_code(world.motor)
    rc, out, _ = _run(world, capsys)
    assert rc == 0
    assert "0 focales derivados" in out
    rc, out, _ = _run(world, capsys, "--json", "--focal", "docs/fuente.md")
    assert rc == 0
    payload = json.loads(out)
    assert payload["status"] == "empty"
    assert payload["candidates"] == []
    assert payload["focal"]["docs/fuente.md"] == "CONSERVAR"


def test_428f_release_only_when_complete(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Before: focal files are complete or incomplete; During: classify; After: only complete files release."""
    world = _focal_world(tmp_path, cherry_pick=False)
    extra = [
        "--json",
        "--focal",
        "tests/unit/test_changed_428f.py",
        "tests/unit/test_lejos_428f.py",
        "tests/unit/test_no_existe_428f.py",
        "lib/viejo.py",
    ]
    rc, out, _ = _run(world, capsys, *extra)
    payload = json.loads(out)
    assert rc == 0
    assert payload["focal"] == {
        "tests/unit/test_changed_428f.py": "SOLTAR",
        "tests/unit/test_lejos_428f.py": "CONSERVAR",
        "tests/unit/test_no_existe_428f.py": "CONSERVAR",
        "lib/viejo.py": "CONSERVAR",
    }

    original = sp.derive_ticket_focales

    def remove_one(*args, **kwargs):
        result = original(*args, **kwargs)
        result["candidates"] = [
            candidate
            for candidate in result["candidates"]
            if candidate != "tests/unit/test_changed_428f.py::test_uno"
        ]
        return result

    monkeypatch.setattr(sp, "derive_ticket_focales", remove_one)
    rc, out, _ = _run(world, capsys, *extra)
    assert rc == 0
    assert json.loads(out)["focal"]["tests/unit/test_changed_428f.py"] == "CONSERVAR"


@pytest.mark.parametrize("module", ["suite_preflight.py", "integrate_ticket.py"])
@pytest.mark.parametrize("mutation", ["distinto", "ausente"])
def test_428f_code_other_than_the_motor_is_unverifiable(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], module: str, mutation: str
) -> None:
    """Before: one motor copy is absent or different; During: verify code; After: rc 2 and no stdout."""
    world = _focal_world(tmp_path, cherry_pick=False)
    path = world.motor / "scripts" / "flight" / module
    if mutation == "distinto":
        path.write_text("# otro\n", encoding="ascii")
    else:
        path.unlink()
    rc, out, err = _run(world, capsys, "--json")
    assert rc == 2
    assert out == ""
    assert err.startswith("NO VERIFICABLE")


@pytest.mark.parametrize("render", ["texto", "json"])
@pytest.mark.parametrize("failure", ["registro", "conflicto", "no-ff", "ref"])
def test_428f_failure_prints_no_list(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], render: str, failure: str
) -> None:
    """Before: one gate failure is prepared; During: list in both render modes; After: stdout is empty."""
    if failure == "registro":
        world = _non_ff_world(tmp_path)
        _commit(
            world.cand,
            ".agent/config/producer_registry.yaml",
            "productores: [\n",
            f"{TICKET}: registro roto",
        )
        _refresh_tip(world)
        _install_motor_code(world.motor)
        candidate = world.tip
        extra = []
    elif failure == "conflicto":
        world = _non_ff_world(
            tmp_path,
            candidate_change=("src/conflict.py", "candidate\n", f"{TICKET}: candidate"),
            flight_change=("src/conflict.py", "flight\n", "vuelo: conflict"),
        )
        _install_motor_code(world.motor)
        candidate = world.tip
        extra = ["--cherry-pick"]
    elif failure == "no-ff":
        world = _non_ff_world(
            tmp_path,
            flight_change=("src/flight.py", "flight\n", "vuelo: advance"),
        )
        _install_motor_code(world.motor)
        candidate = world.tip
        extra = []
    else:
        world = _focal_world(tmp_path, cherry_pick=False)
        candidate = "no-existe"
        extra = []
    if render == "json":
        extra = [*extra, "--json", "--focal", "tests/unit/test_nada.py"]
    else:
        extra = [*extra, "--focal", "tests/unit/test_nada.py"]
    rc, out, err = _run(
        type("World", (), {"motor": world.motor, "tip": candidate})(), capsys, *extra
    )
    assert rc == {"conflicto": 1, "no-ff": 1}.get(failure, 2)
    assert out == ""
    assert err.startswith("FAIL" if rc == 1 else "NO VERIFICABLE")


def test_428k_k07_the_second_part_is_kept(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Before: a changed source is consumed only by the second suite part.
    During: derive and list focal files. After: the consumer is conserved.
    """
    reader = "tests/unit/test_lee_428k.py"
    nueva = "tests/unit/test_nueva_428k.py"
    world = _non_ff_world(
        tmp_path,
        extra_base_files={
            "docs/y.md": "old\n",
            reader: 'from pathlib import Path\n\ndef test_lee():\n    Path("docs/y.md").read_text()\n',
        },
    )
    _commit(world.cand, "docs/y.md", "new\n", f"{TICKET}: docs")
    _commit(
        world.cand, nueva, "def test_nueva():\n    assert True\n", f"{TICKET}: nueva"
    )
    _refresh_tip(world)
    _install_motor_code(world.motor)
    observed: list[dict] = []
    original = sp.derive_ticket_focales

    def spy(*args, **kwargs):
        """Before: the real derivation is called by the gate. During: record it.
        After: return the unchanged derivation result.
        """
        result = original(*args, **kwargs)
        observed.append(result)
        return result

    monkeypatch.setattr(sp, "derive_ticket_focales", spy)
    rc, out, _ = _run(
        world,
        capsys,
        "--json",
        "--focal",
        reader,
        nueva,
    )
    payload = json.loads(out)
    assert payload["focal"] == {reader: "CONSERVAR", nueva: "SOLTAR"}, (
        f"k-07 focal: {payload}"
    )
    assert rc == 0, f"k-07 rc: {rc}"
    assert payload["candidates"] == [f"{nueva}::test_nueva"], f"k-07 primera: {payload}"
    assert observed[-1]["sources"]["path_consumers"]["second"] == [reader], (
        f"k-07 segunda: {observed}"
    )
