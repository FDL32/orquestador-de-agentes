"""WOT-2026-440m: one program for the batches, judged on what the queue answers.

Before: every case makes its own small Git tree inside the sandbox of the motor.
During: the real queue step and a real pytest collection answer; nothing is faked
    but the runner, which writes the same seal as the real one.
After: a batch is worth exactly what it declared, and its tree is as it was.
"""

from __future__ import annotations

import json
import py_compile
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from scripts.flight import cola_pytest as cola, llama_pruebas, tanda


CODE = "src/uno.py"
TEST = "tests/unit/test_uno.py"
RUNNER = "scripts/run_pytest_safe.py"
FILES = {
    "pytest.ini": "[pytest]\nmarkers =\n    integration: x\n    eval: x\n",
    ".gitignore": ".agent/runtime/\n__pycache__/\ntests/sandbox/\n",
    CODE: "def suma(a, b):\n    return a + b\n",
    "runtime/__init__.py": "",
    "runtime/project_root.py": "",
    "tests/__init__.py": "",
    "tests/conftest.py": "",
    "tests/unit/__init__.py": "",
    TEST: (
        "from pathlib import Path\n"
        "import pytest\n"
        "from src.uno import suma\n\n\n"
        "@pytest.fixture\n"
        "def dos():\n"
        "    yield 2\n\n\n"
        "@pytest.mark.parametrize(('a', 'b'), [(1, 3), (0, 2)], ids=['uno', 'cero'])\n"
        "def test_suma(a, b, dos):\n"
        "    assert suma(a, dos) == b, 'mal sumado'\n\n\n"
        "def test_caja(tmp_path):\n"
        "    assert (tmp_path / 'x').write_text('x') == 1\n"
        "    assert Path.cwd() in tmp_path.parents\n\n\n"
        "def test_registro(caplog):\n"
        "    assert caplog\n\n\n"
        "@pytest.mark.parametrize('dos', [1], indirect=True)\n"
        "def test_indirecta(dos):\n"
        "    assert dos == 2\n\n\n"
        "async def test_asincrona():\n"
        "    assert False\n\n\n"
        "@pytest.mark.skip\n"
        "def test_apartada():\n"
        "    assert True\n"
    ),
    # Like the real runner: the seal has every result, stdout only the failures.
    RUNNER: """
import json, os, subprocess, sys
from datetime import datetime, timezone
from pathlib import Path

def stream_pytest(command, log_path):
    done = subprocess.run(command, env=dict(os.environ))
    return done.returncode, [], [], False

def main():
    cases = sys.argv[sys.argv.index("--") + 1 :]
    now = datetime.now(timezone.utc).isoformat()
    seal = {"started_at": now, "pytest_args": ["-m", "x", *cases]}
    calls = [c for c in cases if "::" in c]
    calls = calls or [cases[0] + "::test_suma[uno]", cases[0] + "::test_caja"]
    order = [sys.executable, "-B", PROGRAM, "--raiz", ".", *calls]
    done = subprocess.run(order, capture_output=True, text=True)
    answer = json.loads(done.stdout)
    seal["test_statuses"] = {k: v[0] for k, v in answer.items()}
    for case, (_state, why) in answer.items():
        print("____", case.split("::", 1)[1], "____")
        print(why)
    out = Path(".agent/runtime/pytest-safe")
    out.mkdir(parents=True, exist_ok=True)
    (out / "last-run.json").write_text(json.dumps(seal), encoding="utf-8")
    return done.returncode

if __name__ == "__main__":
    raise SystemExit(main())
""",
}
RED = {
    "nombre": "m1",
    "cambia": [[CODE, "a + b", "a - b"]],
    "casos": [f"{TEST}::test_suma[uno]", f"{TEST}::test_suma[cero]"],
    "caen": [f"{TEST}::test_suma[uno]", f"{TEST}::test_suma[cero]"],
    "motivo": "^mal sumado",
}
GREEN = {
    "nombre": "nuevas",
    "casos": [f"{TEST}::test_suma[uno]", f"{TEST}::test_caja"],
}
WHOLE = {"nombre": "focal", "casos": [TEST]}
GIT = [
    *("-c", "core.autocrlf=false", "-c", "core.safecrlf=false"),
    *("-c", "user.name=Test", "-c", "user.email=test@example.invalid"),
]


def _git(tree: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *GIT, *args], cwd=tree, capture_output=True, text=True, check=True
    ).stdout.strip()


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    """A delivery of two commits; the first one had another ``suma``."""
    root = tmp_path / "arbol"
    program = f"PROGRAM = {str(Path(llama_pruebas.__file__).resolve())!r}\n"
    for name, text in FILES.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        text = program * (name == RUNNER) + text
        (root / name).write_text(text, encoding="utf-8", newline="\n")
    _git(root, "init", "-q")
    good = (root / CODE).read_bytes()
    (root / CODE).write_bytes(b"def suma(a, b):\n    return 0\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "antes")
    (root / CODE).write_bytes(good)
    _git(root, "commit", "-qam", "entrega")
    return root


def _declare(tree: Path, *steps: dict[str, Any]) -> Path:
    path = tree.parent / "tanda.json"
    path.write_text(json.dumps({"arbol": str(tree), "pasos": steps}), encoding="utf-8")
    return path


def _run(tree: Path, monkeypatch, *steps: dict[str, Any]) -> tuple[int, dict]:
    """Before: tree is clean. During: run the batch against the real queue step.
    After: return its rc and the entry the queue kept.
    """
    path = _declare(tree, *steps)
    flight = tree.parent / "vuelo"
    entry = {
        "id": "0001-WOT-2026-440m",
        "secuencia": 1,
        "ticket": "WOT-2026-440m",
        "arbol": str(tree),
        "commit": _git(tree, "rev-parse", "HEAD"),
        "modo": "cherry-pick",
        "guion": "x",
        "guion_sha256": "0" * 64,
        "minutos": 5,
        "plazo_minutos": 5,
        "pasos_declarados": {
            step["nombre"]: "rojo" if "caen" in step else "verde" for step in steps
        },
        "estado": "en_tanda",
        "pasos": {},
    }
    (flight / "cola_pytest").mkdir(parents=True)
    cola._atomic_write(flight / "cola_pytest" / f"{entry['id']}.json", entry)
    monkeypatch.setenv("COLA_PYTEST_FLIGHT_DIR", str(flight))
    monkeypatch.setenv("COLA_PYTEST_ENTRADA", entry["id"])
    monkeypatch.setenv("COLA_PYTEST_PROGRAMA", str(Path(cola.__file__).resolve()))
    rc = tanda.main(["corre", str(path)])
    return rc, cola._load_entry(flight, entry["id"]) or {}


def test_440m_a_batch_is_what_it_declares(tree: Path, monkeypatch, capsys) -> None:
    """Before: two green steps, a mutant and the file of before. During: run them.
    After: all are worth, the queue kept every result and the tree is clean.
    """
    old = {**RED, "nombre": "antes", "cambia": [[CODE, None, None]]}
    rc, entry = _run(tree, monkeypatch, GREEN, WHOLE, RED, old)
    out = capsys.readouterr()
    assert rc == 0, out.out + out.err
    assert "FIN no valen: ninguno" in out.out
    assert "m1: recogidas=- delegadas=0 ejecutadas=2 vale" in out.out
    assert entry["pasos"]["m1"]["rojas"] == sorted(RED["caen"]), "the queue names them"
    assert _git(tree, "status", "--porcelain") == ""


@pytest.mark.parametrize(
    ("order", "change", "reason"),
    [
        ("corre", {"motivo": "otra cosa"}, "cae por otro motivo"),
        (
            "corre",
            {"caen": RED["caen"][:1]},
            "sobran ['tests/unit/test_uno.py::test_suma[cero]",
        ),
        (
            "ensaya",
            {"cambia": [[CODE, "a + b", "b + a"]]},
            "faltan ['tests/unit/test_uno.py",
        ),
        (
            "corre",
            {"cambia": [[CODE, "a + b", "a + c"]], "motivo": "mal sumado"},
            "cae por otro motivo",
        ),
    ],
    ids=["motivo", "cae_otra", "no_muerde", "otro_fallo"],
)
def test_440m_a_red_step_falls_as_declared_or_is_not_worth(
    tree: Path, monkeypatch, capsys, order: str, change: dict, reason: str
) -> None:
    """Before: a mutant that does not do what it says. During: run or rehearse it.
    After: both say the same reason, and the rehearsal says it before the queue.
    """
    step = {**RED, **change}
    if order == "corre":
        rc, _entry = _run(tree, monkeypatch, GREEN, step)
    else:
        rc = tanda.main(["ensaya", str(_declare(tree, GREEN, step))])
    out = capsys.readouterr().out
    assert rc == 1, out
    assert reason in out
    assert _git(tree, "status", "--porcelain") == ""


def test_440m_without_its_greens_the_reds_do_not_run(
    tree: Path, monkeypatch, capsys
) -> None:
    """Before: the green step falls on the delivery itself. During: run the batch.
    After: it stops there; a mutant over red code says nothing.
    """
    broken = {**GREEN, "cambia": [[CODE, "a + b", "a - b"]]}
    rc, entry = _run(tree, monkeypatch, broken, RED)
    assert rc == 1, capsys.readouterr().out
    assert set(entry["pasos"]) == {"nuevas"}


def test_440m_a_runner_that_fails_without_a_failed_test_is_not_worth(
    tree: Path, monkeypatch, capsys
) -> None:
    """Before: every test that has a result passed, and the runner says 3: a leak, a
    cut run. During: run the green step. After: it is not worth, with the code.
    """
    ending = "    return done.returncode\n\nif __name__"
    cut = {
        **WHOLE,
        "cambia": [[RUNNER, ending, ending.replace("done.returncode", "3")]],
    }
    rc, _entry = _run(tree, monkeypatch, cut)
    out = capsys.readouterr().out
    assert rc == 1 and "por malo: codigo 3" in out, out


def test_440m_a_case_that_cannot_be_called_is_not_a_failure(tree: Path) -> None:
    """Before: an id that is gone, a fixture of pytest, a value for a fixture, an
    async test and one set aside. During: call them on their own.
    After: the first four are missing, so no step can count them as red or green,
    and the last one is skipped, as it will be in the batch.
    """
    names = ["test_suma[otro]", "test_registro", "test_indirecta[1]"]
    names += ["test_asincrona", "test_apartada"]
    cases = [f"{TEST}::{name}" for name in names]
    done = subprocess.run(
        [sys.executable, "-B", llama_pruebas.__file__, "--raiz", str(tree), *cases],
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 1, done.stderr
    states = [json.loads(done.stdout)[case][0] for case in cases]
    assert states == [*["missing"] * 4, "skipped"]


@pytest.mark.parametrize(
    ("step", "reason"),
    [
        ({**GREEN, "casos": [f"{TEST}::test_retirada"]}, "no se recoge"),
        ({**RED, "cambia": [["tests/conftest.py", None, None]]}, "sobran []"),
        (
            {**RED, "cambia": [[CODE, "def suma", "raise ValueError\ndef suma"]]},
            "no se recoge",
        ),
        (
            {
                **RED,
                "cambia": [[RUNNER, "dict(os.environ)", '{"PYTHONHOME": "no-existe"}']],
            },
            "no se recoge",
        ),
    ],
    ids=["retirada", "sin_efecto", "no_importa", "sin_entorno"],
)
def test_440m_the_rehearsal_collects_with_the_change_in_place(
    tree: Path, capsys, step: dict, reason: str
) -> None:
    """Before: an id that is gone, or a change that breaks the collection.
    During: rehearse. After: it is said before pointing, with pytest's own words.
    """
    assert tanda.main(["ensaya", str(_declare(tree, step))]) == 1
    assert reason in capsys.readouterr().out


def test_440m_the_rehearsal_puts_its_folders_inside_the_tree(
    tree: Path, capsys
) -> None:
    """Before: test_caja asserts where its folder is, and one file is whole.
    During: rehearse. After: it passes, the whole file is collected and declared as
    not called, and nothing is left.
    """
    assert tanda.main(["ensaya", str(_declare(tree, GREEN, WHOLE))]) == 0
    out = capsys.readouterr().out
    assert "nuevas: recogidas=2 llamadas=2 sin_llamar=- vale" in out
    assert f"focal: recogidas=7 llamadas=0 sin_llamar={TEST} vale" in out
    assert list((tree / "tests" / "sandbox").iterdir()) == []


@pytest.mark.parametrize(
    ("results", "handed", "reason"),
    [
        ({}, [TEST], None),
        ({}, [], "ni delegada ni aprobada"),
        ({f"{TEST}::a": "passed", f"{TEST}::b": "skipped"}, [], None),
        ({f"{TEST}::a": "skipped"}, [], "ni delegada ni aprobada"),
        ({f"{TEST}::a": "failed"}, [TEST], "caen ["),
        ({"tests/unit/test_uno.pyx::a": "passed"}, [], "ni delegada ni aprobada"),
    ],
    ids=["delegada", "nada", "una_omitida", "solo_omitidas", "cae", "otro_fichero"],
)
def test_440m_collected_handed_over_and_run_are_three_things(
    results: dict, handed: list, reason: str | None
) -> None:
    """Before: the queue answers a whole file in every way it can. During: judge.
    After: handing it over is worth; an empty answer is not.
    """
    problem = tanda.juzga(WHOLE, {"pruebas": results, "delegadas": handed}, "")
    fits = problem is None if reason is None else reason in str(problem)
    assert fits, f"juzga: {problem}"


@pytest.mark.parametrize(
    "step",
    [
        {"nombre": "a b", "casos": [TEST]},
        {"nombre": "x"},
        {**RED, "motivo": ""},
        {**RED, "motivo": ".*"},
        {**RED, "motivo": "("},
        {**RED, "caen": ["otra"]},
        {**RED, "soltar": True},
        {**GREEN, "reintenta": 3},
        {**RED, "cambia": [[CODE, "a + b"]]},
        {**RED, "cambia": [[CODE, "a + b", None]]},
        {**RED, "cambia": None},
        {**RED, "caen": [["x"]]},
        {**GREEN, "nombre": None},
    ],
    ids=[
        "nombre",
        "sin_casos",
        "sin_motivo",
        "motivo_de_todo",
        "motivo_roto",
        "cae_no_pedida",
        "suelta",
        "clave",
        "cambio_a_medias",
        "nuevo_nulo",
        "cambio_nulo",
        "caen_sin_texto",
        "nombre_nulo",
    ],
)
def test_440m_a_bad_declaration_runs_nothing(tree: Path, capsys, step: dict) -> None:
    """Before: one step is not well said. During: ask for its colours.
    After: rc 2 and the step is named; a good one prints what the queue wants.
    """
    assert tanda.main(["pasos", str(_declare(tree, step))]) == 2
    assert f"paso {step['nombre'] or '?'}" in capsys.readouterr().err
    assert tanda.main(["pasos", str(_declare(tree, GREEN, RED))]) == 0
    assert capsys.readouterr().out == "nuevas=verde,m1=rojo\n"


@pytest.mark.parametrize(
    ("caen", "output", "reason"),
    [
        (
            [0, 1],
            "____ test_suma[uno] ____\n_ _ _ _ _\nE   mal sumado\n"
            "____ ERROR at setup of test_suma[cero] ____\nE   X: mal sumado\n",
            None,
        ),
        (
            [0, 1],
            "____ test_suma[uno] ____\nE   mal sumado\n"
            "____ test_suma[cero] ____\nE   TypeError: x\n"
            "---- Captured stdout call ----\nE   mal sumado\n",
            f"cae por otro motivo {TEST}::test_suma[cero]: TypeError: x",
        ),
        (
            [0],
            "____ test_suma[uno] ____\nE   mal sumado\n",
            f"{TEST}::test_suma[cero]: ni delegada ni aprobada (sin resultado)",
        ),
    ],
    ids=["las_dos", "una_por_otro", "la_otra_no_corrio"],
)
def test_440m_each_red_falls_by_its_own_reason_and_the_rest_ran(
    caen: list, output: str, reason: str | None
) -> None:
    """Before: a red step of two cases, as pytest prints it. During: judge it.
    After: one good reason does not cover the other case, nor one that did not run.
    """
    step = {**RED, "caen": [RED["casos"][index] for index in caen]}
    results = dict.fromkeys(step["caen"], "failed")
    counted = {"pruebas": results, "delegadas": []}
    assert tanda.juzga(step, counted, output) == reason


def test_440m_a_file_held_for_a_moment_is_still_given_back(
    tree: Path, monkeypatch
) -> None:
    """Before: something holds the file the first time it is given back.
    During: put a change and take it away. After: it is as it was.
    """
    before, restore, calls = (tree / CODE).read_bytes(), tanda.restore, []

    def held(files: dict) -> None:
        calls.append(files)
        if len(calls) == 1:
            raise PermissionError("held")
        restore(files)

    monkeypatch.setattr(tanda, "restore", held)
    with tanda.puesto(tree, [[CODE, "a + b", "a - b"]]):
        assert (tree / CODE).read_bytes() != before
    assert (tree / CODE).read_bytes() == before


def test_440m_the_change_is_undone_when_the_step_breaks(tree: Path) -> None:
    """Before: the second change does not apply. During: put both.
    After: the first one is undone too, byte by byte.
    """
    before = (tree / CODE).read_bytes()
    compiled = Path(py_compile.compile(str(tree / CODE)))
    with tanda.puesto(tree, [[CODE, "a + b", "a - b"]]):
        assert not compiled.exists(), "same size and second: Python would trust it"
    changes = [[CODE, "a + b", "a - b"], [CODE, "no esta", "x"]]
    with (
        pytest.raises(tanda.DeclaracionError, match="sale 0 veces"),
        tanda.puesto(tree, changes),
    ):
        raise AssertionError("it must not enter")
    assert (tree / CODE).read_bytes() == before


def test_440m_a_change_of_two_lines_also_fits_a_crlf_file(tree: Path) -> None:
    """Before: a checkout with CRLF. During: put a change of two lines.
    After: it fits, and the file has no other line ending.
    """
    path = tree / CODE
    path.write_bytes(path.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))
    change = [CODE, "b):\n    return a + b", "b):\n    return a - b"]
    with tanda.puesto(tree, [change]):
        data = path.read_bytes()
    assert b"return a - b\r\n" in data and data.count(b"\n") == data.count(b"\r\n")


def test_440m_a_seal_of_another_run_counts_nothing(tree: Path) -> None:
    """Before: a seal of the same tests, of now. During: ask with its own order,
    another order and a later start. After: only its own run has results.
    """
    subprocess.run(
        [sys.executable, str(tree / RUNNER), "--", *GREEN["casos"]],
        cwd=tree,
        check=True,
        capture_output=True,
    )
    now = cola._local_now()
    early = now - cola.timedelta(minutes=1)
    assert set(cola._cuentas(tree, GREEN["casos"], early).values()) == {"passed"}
    assert cola._cuentas(tree, [TEST], early) == {}
    assert cola._cuentas(tree, GREEN["casos"], now + cola.timedelta(minutes=1)) == {}
