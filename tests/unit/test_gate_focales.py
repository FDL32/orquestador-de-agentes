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


def _428g_integra(
    world,
    llamada: str,
    cherry: bool,
    monkeypatch: pytest.MonkeyPatch,
    candidatos: list[str] | None = None,
    rojo: bool = False,
) -> tuple[int, list[str]]:
    """Before: a toy world and call number are ready for the integration door.
    During: replace only candidate execution and optionally its derived list, then call the door.
    After: return the door result while leaving the production runner untouched after the test.
    """
    if candidatos is not None:
        original_derive = sp.derive_ticket_focales

        def derive(*args, **kwargs):
            """Before: the real focal derivation receives a toy resultant tree.
            During: replace only its candidate list with the requested test list.
            After: return the original derivation result with that list preserved.
            """
            result = original_derive(*args, **kwargs)
            result["candidates"] = list(candidatos)
            return result

        monkeypatch.setattr(sp, "derive_ticket_focales", derive)

    def run_candidates(_root, nodeids, **_kwargs):
        """Before: the integration door has derived candidate node ids.
        During: report green or red without invoking pytest.
        After: return the runner-shaped result consumed by the production door.
        """
        if rojo:
            return {"status": "red", "first_red": nodeids[0] if nodeids else "red"}
        return {"status": "green", "first_red": None}

    monkeypatch.setattr(sp, "_run_candidates", run_candidates)
    return it.integrate(
        TICKET,
        world.tip,
        world.destino,
        world.motor,
        cherry_pick=cherry,
        llamada=llamada,
    )


def _428g_contrasta(
    world,
    capsys: pytest.CaptureFixture[str],
    llamada: str,
    *soltadas: str,
    candidato: str | None = None,
    extras: list[str] | None = None,
    contraste: bool = True,
    incluir_proyecto: bool = False,
) -> tuple[int, str, str]:
    """Before: a world, candidate and optional released files identify a contrast query.
    During: invoke the real gate entry point and capture all three observable streams.
    After: return its code, stdout and stderr without interpreting the result.
    """
    capsys.readouterr()
    args = ["--motor-root", str(world.motor), "--candidate", candidato or world.tip]
    if contraste:
        args.append("--contraste")
    if llamada:
        args.extend(["--llamada", llamada])
    if soltadas:
        args.extend(["--soltadas", *soltadas])
    if extras:
        args.extend(extras)
    if contraste or incluir_proyecto:
        args.extend(["--project-root", str(world.destino)])
    rc = gf.main(args)
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


def _428g_receipt(world, tip: str | None = None) -> tuple[Path, dict]:
    """Before: an integration receipt exists in the toy destination.
    During: load its JSON object from the path selected by the supplied tip or current tip.
    After: return both the path and decoded receipt for explicit test expectations.
    """
    path = it.receipt_path(world.destino, tip or world.tip)
    return path, json.loads(path.read_text(encoding="utf-8"))


def _428g_expected(receipt: dict, llamada: str, *lines: str) -> str:
    """Before: receipt metadata and literal contrast statuses describe one expected listing.
    During: compose the protocol header and the supplied literal result lines.
    After: return the complete newline-terminated output expected from the gate.
    """
    return (
        "\n".join(
            [
                f"INTEGRACION {receipt['head_after']} {receipt['ts']} LLAMADA {llamada}",
                *lines,
            ]
        )
        + "\n"
    )


def test_428g_g05_another_integration_of_the_candidate(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """Before: the same candidate is integrated twice on different motor heads.
    During: contrast the old call and then the newer call with a new motor test.
    After: only the second call is verifiable and all three released files ran.
    """
    n1 = "1" * 32
    n2 = "2" * 32
    world = _focal_world(tmp_path, cherry_pick=True)
    base = world.base
    first = _428g_integra(world, n1, True, monkeypatch)
    assert first[0] == 0, f"g-05 primera: rc {first[0]}"
    assert first[1][0].startswith("OK cherry-pick"), f"g-05 primera: {first[1]}"
    _git(world.motor, "reset", "--hard", base)
    _commit(
        world.motor,
        "tests/unit/test_vuelo2_428g.py",
        "from lib.calc import doble\n\n\ndef test_vuelo2():\n    assert doble(3) == 6\n",
        "vuelo: test adicional 2",
    )
    second = _428g_integra(world, n2, True, monkeypatch)
    assert second[0] == 0, f"g-05 segunda: rc {second[0]}"
    rc_old, out_old, err_old = _428g_contrasta(
        world,
        capsys,
        n1,
        "tests/unit/test_changed_428f.py",
        candidato=world.tip,
    )
    assert (rc_old, out_old) == (2, ""), f"g-05 primera: {(rc_old, out_old)}"
    assert err_old.startswith("NO VERIFICABLE"), f"g-05 primera: error {err_old!r}"
    rc_new, out_new, err_new = _428g_contrasta(
        world,
        capsys,
        n2,
        "tests/unit/test_changed_428f.py",
        "tests/unit/test_calc_user_428f.py",
        "tests/unit/test_vuelo2_428g.py",
        candidato=world.tip,
    )
    _path, receipt = _428g_receipt(world, _git(world.motor, "rev-parse", "HEAD"))
    expected = _428g_expected(
        receipt,
        n2,
        "CORRIDA tests/unit/test_changed_428f.py",
        "CORRIDA tests/unit/test_calc_user_428f.py",
        "CORRIDA tests/unit/test_vuelo2_428g.py",
    )
    assert rc_new == 0, f"g-05 segunda: rc {rc_new}"
    assert out_new == expected, f"g-05 segunda: salida {out_new!r}"
    assert err_new == "", f"g-05 segunda: errores {err_new!r}"


@pytest.mark.parametrize("cherry", [False, True], ids=["ff", "cherry"])
def test_428g_g06_two_tries_on_the_same_head(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    cherry: bool,
) -> None:
    """Before: two successful calls use the same base head and frozen receipt time.
    During: undo the first toy integration and contrast both call numbers after the retry.
    After: the old call is rejected and the new call alone is valid with the expected receipt count.
    """
    n1 = "1" * 32
    n2 = "2" * 32
    world = _focal_world(tmp_path, cherry_pick=cherry)
    _install_motor_code(world.motor)
    real_datetime = it.datetime

    class FrozenDateTime:
        """Before: receipt time must not vary between the two toy integrations.
        During: provide the fixed datetime factory expected by integrate_ticket.
        After: every receipt created in this test has the same timestamp.
        """

        @classmethod
        def now(cls, tz=None):
            """Before: the production clock asks for an aware current datetime.
            During: return the fixed instant with the requested timezone.
            After: callers receive a stable datetime suitable for ISO rendering.
            """
            return real_datetime(2026, 12, 28, 12, 0, 0, tzinfo=tz)

    monkeypatch.setattr(it, "datetime", FrozenDateTime)
    if cherry:
        monkeypatch.setenv("GIT_COMMITTER_DATE", "2026-12-28T12:00:01+00:00")
    first = _428g_integra(world, n1, cherry, monkeypatch)
    assert first[0] == 0, f"g-06 primera: rc {first[0]}"
    first_head = _git(world.motor, "rev-parse", "HEAD")
    first_receipt = _428g_receipt(world, first_head if cherry else world.tip)[1]
    _git(world.motor, "reset", "--hard", first_receipt["base_head"])
    second_candidates = [
        "tests/unit/test_changed_428f.py::test_dos",
        "tests/unit/test_calc_user_428f.py::test_doble",
        "tests/unit/test_viejo_user_428f.py::test_viejo",
    ]
    if cherry:
        monkeypatch.setenv("GIT_COMMITTER_DATE", "2026-12-28T12:00:02+00:00")
    second = _428g_integra(world, n2, cherry, monkeypatch, candidatos=second_candidates)
    assert second[0] == 0, f"g-06 segunda: rc {second[0]}"
    rc_old, out_old, err_old = _428g_contrasta(
        world,
        capsys,
        n1,
        "tests/unit/test_changed_428f.py",
        candidato=world.tip,
    )
    assert (rc_old, out_old) == (2, ""), f"g-06 primera: {(rc_old, out_old)}"
    assert err_old.startswith("NO VERIFICABLE"), f"g-06 primera: error {err_old!r}"
    rc_new, out_new, err_new = _428g_contrasta(
        world,
        capsys,
        n2,
        "tests/unit/test_changed_428f.py",
        "tests/unit/test_calc_user_428f.py",
        candidato=world.tip,
    )
    _path, receipt = _428g_receipt(
        world, world.tip if not cherry else _git(world.motor, "rev-parse", "HEAD")
    )
    expected = _428g_expected(
        receipt,
        n2,
        "NO CORRIDA tests/unit/test_changed_428f.py",
        "CORRIDA tests/unit/test_calc_user_428f.py",
    )
    receipts = sorted((world.destino / it.RECEIPTS_REL).glob("*.json"))
    assert rc_new == 1, f"g-06 segunda: rc {rc_new}"
    assert out_new == expected, f"g-06 segunda: salida {out_new!r}"
    assert err_new == "", f"g-06 segunda: errores {err_new!r}"
    assert len(receipts) == (2 if cherry else 1), f"g-06 recibos: {len(receipts)}"
    values = [json.loads(path.read_text(encoding="utf-8")) for path in receipts]
    if cherry:
        observed = {(item["base_head"], item["ts"]) for item in values}
        assert len(observed) == 1, f"g-06 reloj: {observed}"
    else:
        assert values[0]["ts"] == "2026-12-28T12:00:00+00:00", (
            f"g-06 reloj: {values[0]['ts']}"
        )


@pytest.mark.parametrize("cherry", [False, True], ids=["ff", "cherry"])
def test_428g_g06_a_red_second_try(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    cherry: bool,
) -> None:
    """Before: the first call is green and its integration is undone.
    During: the second call reports a red candidate runner and is then contrasted.
    After: both calls are unverifiable because the red retry leaves no valid receipt.
    """
    n1 = "1" * 32
    n2 = "2" * 32
    world = _focal_world(tmp_path, cherry_pick=cherry)
    first = _428g_integra(world, n1, cherry, monkeypatch)
    assert first[0] == 0, f"g-06 primera: rc {first[0]}"
    first_head = _git(world.motor, "rev-parse", "HEAD")
    first_receipt = _428g_receipt(world, first_head if cherry else world.tip)[1]
    _git(world.motor, "reset", "--hard", first_receipt["base_head"])
    second = _428g_integra(world, n2, cherry, monkeypatch, rojo=True)
    assert second[0] == 1, f"g-06 segunda: rojo {second[0]}"
    old_rc, old_out, old_err = _428g_contrasta(
        world,
        capsys,
        n1,
        "tests/unit/test_changed_428f.py",
        candidato=world.tip,
    )
    assert (old_rc, old_out) == (2, ""), f"g-06 primera: {(old_rc, old_out)}"
    assert old_err.startswith("NO VERIFICABLE"), f"g-06 primera: error {old_err!r}"
    rc, out, err = _428g_contrasta(
        world,
        capsys,
        n2,
        "tests/unit/test_changed_428f.py",
        candidato=world.tip,
    )
    assert (rc, out) == (2, ""), f"g-06 segunda: {(rc, out)}"
    assert err.startswith("NO VERIFICABLE"), f"g-06 segunda: error {err!r}"


@pytest.mark.parametrize(
    "caso",
    ["entera", "todos", "parte", "fantasma", "lista_vacia", "cambia_despues", "varios"],
    ids=[
        "entera",
        "todos",
        "parte",
        "fantasma",
        "lista_vacia",
        "cambia_despues",
        "varios",
    ],
)
def test_428g_g07_only_what_ran_whole_counts(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    caso: str,
) -> None:
    """Before: one green integration records a selected complete or incomplete focal list.
    During: contrast one or more released files, including missing and changed-tree cases.
    After: only complete recorded coverage returns CORRIDA and rc zero.
    """
    n1 = "1" * 32
    world = _focal_world(tmp_path, cherry_pick=False)
    full = [
        "tests/unit/test_changed_428f.py::test_dos",
        "tests/unit/test_changed_428f.py::test_uno",
        "tests/unit/test_calc_user_428f.py::test_doble",
        "tests/unit/test_viejo_user_428f.py::test_viejo",
    ]
    selected = full
    if caso == "entera":
        selected = ["tests/unit/test_changed_428f.py"]
    elif caso in {"parte", "varios"}:
        selected = [
            item for item in full if item != "tests/unit/test_changed_428f.py::test_uno"
        ]
    elif caso == "fantasma":
        selected = [*full, "tests/unit/test_fantasma_428g.py"]
    integration_candidates = (
        selected if caso in {"entera", "parte", "varios", "fantasma"} else None
    )
    first = _428g_integra(
        world, n1, False, monkeypatch, candidatos=integration_candidates
    )
    assert first[0] == 0, f"g-07 salida: integra rc {first[0]}"
    if caso == "lista_vacia":
        monkeypatch.setattr(sp, "_nodeids_for_file", lambda *_args, **_kwargs: [])
    if caso == "cambia_despues":
        _commit(
            world.motor,
            "tests/unit/test_changed_428f.py",
            "def test_uno():\n    assert True\n\ndef test_dos():\n    assert True\n\ndef test_tres():\n    assert True\n",
            "vuelo: test despues",
        )
    if caso in {"entera", "todos", "parte", "cambia_despues"}:
        soltadas = ["tests/unit/test_changed_428f.py"]
    elif caso == "fantasma":
        soltadas = ["tests/unit/test_fantasma_428g.py"]
    elif caso == "varios":
        soltadas = [
            "tests/unit/test_changed_428f.py",
            "tests/unit/test_calc_user_428f.py",
        ]
    else:
        soltadas = ["tests/unit/test_changed_428f.py"]
    rc, out, err = _428g_contrasta(world, capsys, n1, *soltadas)
    _path, receipt = _428g_receipt(world)
    statuses = {
        "entera": (0, ["CORRIDA tests/unit/test_changed_428f.py"]),
        "todos": (0, ["CORRIDA tests/unit/test_changed_428f.py"]),
        "parte": (1, ["NO CORRIDA tests/unit/test_changed_428f.py"]),
        "fantasma": (1, ["NO CORRIDA tests/unit/test_fantasma_428g.py"]),
        "lista_vacia": (1, ["NO CORRIDA tests/unit/test_changed_428f.py"]),
        "cambia_despues": (0, ["CORRIDA tests/unit/test_changed_428f.py"]),
        "varios": (
            1,
            [
                "NO CORRIDA tests/unit/test_changed_428f.py",
                "CORRIDA tests/unit/test_calc_user_428f.py",
            ],
        ),
    }
    expected_rc, expected_lines = statuses[caso]
    expected = _428g_expected(receipt, n1, *expected_lines)
    assert rc == expected_rc, f"g-07 salida: rc {rc}"
    assert out == expected, f"g-07 salida: {out!r}"
    assert err == "", f"g-07 errores: {err!r}"


@pytest.mark.parametrize(
    "caso",
    [
        "dos",
        "ninguno",
        "otro_candidato",
        "attest",
        "no_aplicado",
        "sin_audit",
        "sin_focales",
        "focales_nulo",
        "focales_mezcla",
        "sin_ts",
        "codigo",
        "git_historia",
        "git_arbol",
        "git_blob",
    ],
    ids=[
        "dos",
        "ninguno",
        "otro_candidato",
        "attest",
        "no_aplicado",
        "sin_audit",
        "sin_focales",
        "focales_nulo",
        "focales_mezcla",
        "sin_ts",
        "codigo",
        "git_historia",
        "git_arbol",
        "git_blob",
    ],
)
def test_428g_g08_what_is_not_recorded_is_not_good(  # noqa: C901
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    caso: str,
) -> None:
    """Before: a valid receipt is created and one recorded fact is then corrupted.
    During: ask the contrast gate to validate that receipt or its Git evidence.
    After: every missing or inconsistent fact fails closed with no CORRIDA output.
    """
    n1 = "1" * 32
    n2 = "2" * 32
    world = _focal_world(tmp_path, cherry_pick=False)
    first = _428g_integra(world, n1, False, monkeypatch)
    assert first[0] == 0, f"g-08 rc: antes {first[0]}"
    receipt_path, receipt = _428g_receipt(world)
    before_rc, before_out, before_err = _428g_contrasta(
        world,
        capsys,
        n1,
        "tests/unit/test_changed_428f.py",
    )
    before_expected = _428g_expected(
        receipt,
        n1,
        "CORRIDA tests/unit/test_changed_428f.py",
    )
    assert before_rc == 0, f"g-08 antes: rc {before_rc}"
    assert before_out == before_expected, f"g-08 salida: {before_out!r}"
    assert before_err == "", f"g-08 causa: {before_err!r}"
    if caso == "dos":
        receipt_path.with_name("f" * 40 + ".json").write_text(
            receipt_path.read_text(encoding="utf-8"), encoding="utf-8"
        )
        assert len(it.receipts_with_call(world.destino, n1)) == 2, (
            f"g-08 rc: recibos {it.receipts_with_call(world.destino, n1)}"
        )
    elif caso in {"ninguno", "otro_candidato"}:
        pass
    elif caso == "attest":
        receipt["mode"] = "attest"
        receipt["merged"] = False
    elif caso == "no_aplicado":
        receipt["merged"] = False
    elif caso == "sin_audit":
        receipt["audit_ok"] = False
    elif caso == "sin_focales":
        receipt.pop("focales")
    elif caso == "focales_nulo":
        receipt["focales"] = None
    elif caso == "focales_mezcla":
        receipt["focales"] = [*receipt["focales"], 7]
    elif caso == "sin_ts":
        receipt["ts"] = 5
    elif caso == "codigo":
        motor_copy = world.motor / "scripts" / "flight" / "suite_preflight.py"
        motor_copy.write_text(
            motor_copy.read_text(encoding="utf-8") + "\n# cambiado\n", encoding="utf-8"
        )
    elif caso == "git_historia":
        monkeypatch.setattr(it, "_tip_in_head", lambda *_args, **_kwargs: None)
    elif caso == "git_arbol":
        original_git = it._git

        def broken_tree(root, *args):
            """Before: the contrast needs to enumerate a released Git tree.
            During: fail only the ls-tree query and delegate all other Git calls.
            After: the gate receives an unreadable tree response for this case.
            """
            if "ls-tree" in args:
                return -1, ""
            return original_git(root, *args)

        monkeypatch.setattr(it, "_git", broken_tree)
    elif caso == "git_blob":
        import subprocess

        original_run = gf.subprocess.run

        def broken_blob(args, **kwargs):
            """Before: the contrast needs to read a released blob from Git.
            During: fail only cat-file and delegate every other subprocess call.
            After: the gate receives an unreadable blob response for this case.
            """
            if "cat-file" in args:
                return subprocess.CompletedProcess(args, 128, b"", b"")
            return original_run(args, **kwargs)

        monkeypatch.setattr(gf.subprocess, "run", broken_blob)
    if caso in {
        "dos",
        "attest",
        "no_aplicado",
        "sin_audit",
        "sin_focales",
        "focales_nulo",
        "focales_mezcla",
        "sin_ts",
    }:
        receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
    candidate = world.base if caso == "otro_candidato" else world.tip
    call = n2 if caso == "ninguno" else n1
    rc, out, err = _428g_contrasta(
        world,
        capsys,
        call,
        "tests/unit/test_changed_428f.py",
        candidato=candidate,
    )
    assert rc == 2, f"g-08 rc: {rc}"
    assert out == "", f"g-08 salida: {out!r}"
    assert err.startswith("NO VERIFICABLE"), f"g-08 causa: {err!r}"


@pytest.mark.parametrize(
    "caso",
    [
        "sin_soltadas",
        "llamada_sola",
        "soltadas_sola",
        "proyecto_solo",
        "con_json",
        "con_cherry",
        "con_focal",
    ],
    ids=[
        "sin_soltadas",
        "llamada_sola",
        "soltadas_sola",
        "proyecto_solo",
        "con_json",
        "con_cherry",
        "con_focal",
    ],
)
def test_428g_g08_options_go_together(  # noqa: C901
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    caso: str,
) -> None:
    """Before: contrast options are prepared either with or without a valid integration.
    During: invoke the gate with one missing or mutually exclusive option combination.
    After: every malformed option set returns rc 2 with empty stdout and a diagnostic.
    """
    n1 = "1" * 32
    world = _focal_world(tmp_path, cherry_pick=False)
    if caso in {"sin_soltadas", "con_json", "con_cherry", "con_focal"}:
        first = _428g_integra(world, n1, False, monkeypatch)
        assert first[0] == 0, f"g-08 rc: opciones integra {first[0]}"
    extras = []
    soltadas: tuple[str, ...] = ("tests/unit/test_changed_428f.py",)
    contraste = True
    llamada = n1
    if caso == "sin_soltadas":
        soltadas = ()
    elif caso == "llamada_sola":
        contraste = False
    elif caso == "soltadas_sola":
        contraste = False
        llamada = ""
    elif caso == "proyecto_solo":
        contraste = False
        llamada = ""
        soltadas = ()
    elif caso == "con_json":
        extras = ["--json"]
    elif caso == "con_cherry":
        extras = ["--cherry-pick"]
    elif caso == "con_focal":
        extras = ["--focal", "tests/unit/test_changed_428f.py"]
    if caso == "llamada_sola":
        soltadas = ()
    if caso == "soltadas_sola":
        soltadas = ("tests/unit/test_changed_428f.py",)
    incluir_proyecto = caso == "proyecto_solo"
    rc, out, err = _428g_contrasta(
        world,
        capsys,
        llamada,
        *soltadas,
        extras=extras,
        contraste=contraste,
        incluir_proyecto=incluir_proyecto,
    )
    assert rc == 2, f"g-08 rc: {rc}"
    assert out == "", f"g-08 salida: {out!r}"
    assert err.startswith("NO VERIFICABLE"), f"g-08 causa: {err!r}"
