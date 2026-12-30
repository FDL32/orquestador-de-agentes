"""Acceptance matrix for repository-walking test recognition."""

from __future__ import annotations

import subprocess
from collections.abc import Iterable
from pathlib import Path

import pytest
from scripts.flight.repo_walk_tests import find_repo_walking_tests


MOTOR_FILES = {
    "scripts/check_inv.py": (
        "from pathlib import Path\nROOT = Path(__file__).resolve().parents[1]\n"
        "def listar(r):\n    return list(r.rglob('*.py'))\n"
        "def check(r=ROOT):\n    return listar(r)\n"
        "def main(argv=None):\n    return check()\n"
    ),
    "scripts/check_nada.py": "def check(r=None):\n    return r\ndef main(argv=None):\n    return 0\n",
    "scripts/check_lejos.py": "from scripts.util_rec import recorre\ndef check(r):\n    return recorre(r)\n",
    "scripts/util_rec.py": (
        "from scripts import check_lejos\nPROJECT_ROOT = 1\n"
        "def recorre(r):\n    return list(r.iterdir())\n"
        "def _check_x(r):\n    return recorre(r)\n"
        "def check_y():\n    return recorre(PROJECT_ROOT)\n"
        "def _safe_walk(r):\n    return r\n"
        "def otra(r):\n    return recorre(r)\n"
    ),
    "scripts/check_ida.py": (
        "from scripts.check_vuelta import check as vuelta\n"
        "def recorre(r):\n    return list(r.rglob('*'))\n"
        "def check(r):\n    return recorre(r)\n"
        "def nada(r):\n    return r\n"
    ),
    "scripts/check_vuelta.py": "from scripts.check_ida import recorre\ndef check(r):\n    return recorre(r)\n",
    ".agent/check_doble.py": "def check(r):\n    return r\n",
    "scripts/check_doble.py": "def check(r):\n    return list(r.rglob('*'))\n",
}


def _git(repo: Path, *args: str) -> None:
    """Run Git only inside the toy repository.

    Before: ``repo`` is the checkout being prepared.
    During: execute the supplied arguments with ``repo`` as cwd.
    After: fail immediately when Git cannot complete.
    """
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def _repo(
    tmp_path: Path, body: str | bytes, test_file: str = "tests/unit/test_j.py"
) -> Path:
    """Create a tracked motor-shaped toy repository.

    Before: ``body`` is the selected test file source.
    During: write motor modules, append the harmless neighbour, and initialize Git.
    After: return the toy checkout ready for the public recognizer.
    """
    repo = tmp_path / "repo"
    for relative, source in MOTOR_FILES.items():
        path = repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
    path = repo / test_file
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(body, bytes):
        path.write_bytes(body)
    else:
        path.write_text(
            body + "\n\ndef test_vecina():\n    assert True\n", encoding="utf-8"
        )
    _git(repo, "init", "-q")
    _git(repo, "add", ".")
    return repo


def _expected(test_file: str, names: Iterable[str]) -> list[str]:
    """Build the exact public node-id strings from short table names.

    Before: ``names`` contains test names or the whole-file marker.
    During: qualify ordinary names with the selected file.
    After: return the exact list shape used by ``find_repo_walking_tests``.
    """
    return [test_file if name == "<file>" else f"{test_file}::{name}" for name in names]


RECORREDORES = [
    pytest.param(
        "import glob\ndef test_a():\n    list(ROOT.glob('*'))", ["test_a"], id="glob"
    ),
    pytest.param(
        "import glob\ndef test_a():\n    glob.glob(str(ROOT / '*.py'))",
        ["test_a"],
        id="glob-glob",
    ),
    pytest.param(
        "def test_a():\n    list((ROOT / 'scripts').rglob('*'))", ["test_a"], id="rglob"
    ),
    pytest.param("def test_a():\n    list(ROOT.iterdir())", ["test_a"], id="iterdir"),
    pytest.param(
        "import os\ndef test_a():\n    os.scandir(ROOT)", ["test_a"], id="os-scandir"
    ),
    pytest.param(
        "import os\ndef test_a():\n    list(os.walk(ROOT))", ["test_a"], id="os-walk"
    ),
    pytest.param(
        "import subprocess\ndef test_a():\n    subprocess.run(['git', 'ls-files'], cwd=ROOT)",
        ["test_a"],
        id="git-ls-files",
    ),
    pytest.param(
        "import subprocess\ndef test_a():\n    subprocess.run(['git', '-C', str(ROOT), 'ls-tree', 'HEAD'])",
        ["test_a"],
        id="git-ls-tree",
    ),
    pytest.param(
        "import subprocess\ndef test_a():\n    subprocess.run(['git', 'grep', 'x'], cwd=ROOT)",
        ["test_a"],
        id="git-grep",
    ),
    pytest.param(
        "import subprocess\ndef _g(r, *a):\n    return subprocess.run(['git', *a], cwd=r)\ndef test_a():\n    _g(ROOT, 'ls-files')",
        ["test_a"],
        id="git-helper",
    ),
    pytest.param(
        "from scripts.util_rec import _safe_walk\ndef test_a():\n    _safe_walk(ROOT)",
        ["test_a"],
        id="safe-walk",
    ),
    pytest.param(
        "def _iter_rglob_tolerant(r):\n    return r\ndef test_a():\n    _iter_rglob_tolerant(ROOT)",
        ["test_a"],
        id="tolerant-rglob",
    ),
]

ORIGENES = [
    pytest.param(
        "from pathlib import Path\ndef test_a():\n    list(Path(__file__).resolve().parents[2].rglob('*'))",
        ["test_a"],
        id="parents",
    ),
    pytest.param(
        "from pathlib import Path\ndef test_a():\n    list(Path(__file__).resolve().parent.parent.parent.rglob('*'))",
        ["test_a"],
        id="parent-chain",
    ),
    pytest.param(
        "from pathlib import Path\ndef test_a():\n    list(Path.cwd().rglob('*'))",
        ["test_a"],
        id="path-cwd",
    ),
    pytest.param(
        "import os\ndef test_a():\n    list(os.walk(os.getcwd()))",
        ["test_a"],
        id="os-getcwd",
    ),
    pytest.param(
        "from pathlib import Path\ndef test_a():\n    list(Path('.').rglob('*'))",
        ["test_a"],
        id="dot-path",
    ),
    pytest.param(
        "from scripts.util_rec import PROJECT_ROOT\ndef test_a():\n    list(PROJECT_ROOT.glob('*'))",
        ["test_a"],
        id="other-root-name",
    ),
    pytest.param(
        "import scripts.util_rec as u\ndef test_a():\n    list(u.PROJECT_ROOT.glob('*'))",
        ["test_a"],
        id="other-root-attribute",
    ),
]

VIAS = [
    pytest.param(
        "def _h():\n    return list(ROOT.glob('*'))\ndef test_a():\n    _h()",
        ["test_a"],
        id="helper",
    ),
    pytest.param(
        "def _h(r):\n    return list(r.glob('*'))\ndef test_a():\n    _h(ROOT)",
        ["test_a"],
        id="helper-root-argument",
    ),
    pytest.param(
        "@pytest.fixture\ndef fx():\n    return list(ROOT.glob('*'))\ndef test_a(fx):\n    pass",
        ["test_a"],
        id="fixture",
    ),
    pytest.param(
        "@pytest.fixture\ndef fx():\n    return list(ROOT.glob('*'))\n@pytest.mark.usefixtures('fx')\ndef test_a():\n    pass",
        ["test_a"],
        id="usefixtures",
    ),
    pytest.param(
        "def _h(r=ROOT):\n    return list(r.glob('*'))\ndef test_a():\n    _h()",
        ["test_a"],
        id="default-value",
    ),
    pytest.param(
        "FS = sorted(ROOT.glob('*'))\ndef test_a():\n    assert FS",
        ["test_a"],
        id="module-variable",
    ),
    pytest.param(
        "FS = sorted(ROOT.glob('*'))\n@pytest.mark.parametrize('f', FS)\ndef test_a(f):\n    pass",
        ["test_a"],
        id="parametrize-variable",
    ),
    pytest.param(
        "@pytest.mark.parametrize('f', sorted(ROOT.glob('*')))\ndef test_a(f):\n    pass",
        ["test_a"],
        id="parametrize-expression",
    ),
    pytest.param(
        "def _h():\n    return list(ROOT.glob('*'))\n@pytest.mark.parametrize('f', _h())\ndef test_a(f):\n    pass",
        ["test_a"],
        id="parametrize-helper",
    ),
    pytest.param(
        "def test_a():\n    for d in (ROOT / 'a', ROOT / 'b'):\n        list(d.glob('*'))",
        ["test_a"],
        id="for",
    ),
    pytest.param(
        "def _r():\n    return ROOT / 'x'\ndef test_a():\n    list(_r().glob('*'))",
        ["test_a"],
        id="helper-return",
    ),
    pytest.param(
        "import unittest\nclass TestK(unittest.TestCase):\n    def setUp(self):\n        self.f = list(ROOT.glob('*'))\n    def test_a(self):\n        assert self.f",
        ["TestK::test_a"],
        id="setUp",
    ),
]

CONTROLES_ENTRAN = [
    pytest.param(
        "from scripts.check_inv import check\ndef test_a():\n    check(ROOT)",
        ["test_a"],
        id="exact-positional",
    ),
    pytest.param(
        "from scripts import check_inv\ndef test_a():\n    check_inv.check(ROOT)",
        ["test_a"],
        id="module-call",
    ),
    pytest.param(
        "from scripts import check_inv\ndef test_a():\n    check_inv.check(r=ROOT)",
        ["test_a"],
        id="exact-keyword",
    ),
    pytest.param(
        "from scripts import check_inv\ndef test_a():\n    check_inv.main(['--root', str(ROOT)])",
        ["test_a"],
        id="root-in-list",
    ),
    pytest.param(
        "from scripts import check_inv\ndef test_a():\n    check_inv.main()",
        ["test_a"],
        id="main-without-arguments",
    ),
    pytest.param(
        "import scripts.check_inv\ndef test_a():\n    scripts.check_inv.check(ROOT)",
        ["test_a"],
        id="dotted-import",
    ),
    pytest.param(
        "from scripts.check_inv import check\ndef test_a():\n    check()",
        ["test_a"],
        id="imported-without-arguments",
    ),
    pytest.param(
        "from scripts.util_rec import _check_x\ndef test_a():\n    _check_x(ROOT)",
        ["test_a"],
        id="underscored-check",
    ),
    pytest.param(
        "from scripts.util_rec import check_y\ndef test_a():\n    check_y()",
        ["test_a"],
        id="control-through-module",
    ),
    pytest.param(
        "from scripts.check_lejos import check\ndef test_a():\n    check(ROOT)",
        ["test_a"],
        id="control-through-import",
    ),
    pytest.param(
        "import subprocess, sys\ndef test_a():\n    subprocess.run([sys.executable, 'scripts/check_inv.py', '--root', str(ROOT)])",
        ["test_a"],
        id="process-command-root",
    ),
    pytest.param(
        "import subprocess, sys\ndef test_a():\n    subprocess.run([sys.executable, 'scripts/check_inv.py'], cwd=ROOT)",
        ["test_a"],
        id="process-cwd-root",
    ),
    pytest.param(
        "import importlib\nm = importlib.import_module('scripts.check_inv')\ndef test_a():\n    m.check(ROOT)",
        ["test_a"],
        id="import-module",
    ),
    pytest.param(
        "import importlib.util\ns = importlib.util.spec_from_file_location('c', ROOT / 'scripts' / 'check_inv.py')\nm = importlib.util.module_from_spec(s)\ndef test_a():\n    m.check(ROOT)",
        ["test_a"],
        id="import-by-path",
    ),
]

CONTROLES_NO_ENTRAN = [
    pytest.param(
        "from scripts.check_nada import check\ndef test_a():\n    check(ROOT)",
        [],
        id="control-does-not-enumerate",
    ),
    pytest.param(
        "from scripts.util_rec import otra\ndef test_a():\n    otra(ROOT)",
        [],
        id="not-check-name",
    ),
    pytest.param(
        "from scripts.check_inv import check\nR1 = Path(__file__).resolve().parents[1]\ndef test_a():\n    check(R1)",
        [],
        id="parents-one-from-unit",
    ),
]

LO_AJENO = [
    pytest.param(
        "def test_a(tmp_path):\n    list(tmp_path.rglob('*'))", [], id="only-tmp-path"
    ),
    pytest.param(
        "import shutil\ndef _m(t):\n    shutil.copytree(ROOT / 'scripts', t)\n    return list(ROOT.glob('*'))\ndef test_a(tmp_path):\n    _m(tmp_path)",
        [],
        id="copytree-helper",
    ),
    pytest.param(
        "import shutil\ndef _m(t):\n    for f in ROOT.glob('*'):\n        shutil.copy2(f, t)\ndef test_a(tmp_path):\n    _m(tmp_path)",
        [],
        id="enumerate-and-copy",
    ),
    pytest.param(
        "import shutil\ndef _m(t):\n    shutil.copy2(ROOT / 'x', t)\ndef test_a(tmp_path):\n    _m(tmp_path)\n    list(ROOT.glob('*'))",
        ["test_a"],
        id="copy-one-then-enumerate",
    ),
    pytest.param(
        "import ast\ndef test_a():\n    list(ast.walk(ast.parse((ROOT / 'x').read_text())))",
        [],
        id="ast-walk",
    ),
    pytest.param(
        "def _h(ROOT):\n    return list(ROOT.glob('*'))\ndef test_a(tmp_path):\n    _h(tmp_path)",
        [],
        id="parameter-hides-root",
    ),
    pytest.param(
        "def test_a(tmp_path):\n    ROOT = tmp_path\n    list(ROOT.glob('*'))",
        [],
        id="local-hides-root",
    ),
    pytest.param(
        "class W:\n    pass\ndef test_a(tmp_path):\n    w = W()\n    w.repo_root = tmp_path\n    list(w.repo_root.glob('*'))",
        [],
        id="object-root-attribute",
    ),
    pytest.param(
        "import subprocess, sys\ndef test_a(tmp_path):\n    subprocess.run([sys.executable, 'scripts/check_inv.py', str(tmp_path)], cwd=ROOT)",
        [],
        id="root-cwd-with-tmp-path",
    ),
]


def _run_table(
    tmp_path: Path,
    body: str,
    ids_esperados: list[str],
    prefix: str = "",
) -> None:
    """Run one table row and compare the complete exact result.

    Before: receive one table body and its expected short node-ids.
    During: construct the toy repository and call the public recognizer.
    After: assert the fully qualified result without filtering or sorting it locally.
    """
    test_file = "tests/unit/test_j.py"
    repo = _repo(tmp_path, prefix + body)
    assert find_repo_walking_tests(repo, [test_file]) == _expected(
        test_file, ids_esperados
    )


@pytest.mark.parametrize("body, ids_esperados", RECORREDORES)
def test_428h_recorridos(body: str, ids_esperados: list[str], tmp_path: Path) -> None:
    """Recognize every h-03 tree walker form.

    Before: receive one supported walker from the table.
    During: analyze it in a tracked toy repository.
    After: compare the exact selected node-id list.
    """
    _run_table(
        tmp_path,
        body,
        ids_esperados,
        "from pathlib import Path\nROOT = Path(__file__).resolve().parents[2]\n",
    )


@pytest.mark.parametrize("body, ids_esperados", ORIGENES)
def test_428h_origenes(body: str, ids_esperados: list[str], tmp_path: Path) -> None:
    """Recognize every h-03 real-root origin.

    Before: receive one root origin from the table.
    During: analyze it in a tracked toy repository.
    After: compare the exact selected node-id list.
    """
    _run_table(tmp_path, body, ids_esperados)


@pytest.mark.parametrize("body, ids_esperados", VIAS)
def test_428h_vias(body: str, ids_esperados: list[str], tmp_path: Path) -> None:
    """Recognize every h-03 data-flow route.

    Before: receive one route through a helper, fixture, value, or setup.
    During: analyze it in a tracked toy repository.
    After: compare the exact selected node-id list.
    """
    _run_table(
        tmp_path,
        body,
        ids_esperados,
        "from pathlib import Path\nimport pytest\nROOT = Path(__file__).resolve().parents[2]\n",
    )


@pytest.mark.parametrize("body, ids_esperados", CONTROLES_ENTRAN)
def test_428h_controles_que_entran(
    body: str, ids_esperados: list[str], tmp_path: Path
) -> None:
    """Recognize every accepted h-04 control invocation.

    Before: receive one accepted control call shape from the table.
    During: analyze it against the tracked toy motor modules.
    After: compare the exact selected node-id list.
    """
    _run_table(
        tmp_path,
        body,
        ids_esperados,
        "from pathlib import Path\nimport importlib\nROOT = Path(__file__).resolve().parents[2]\n",
    )


@pytest.mark.parametrize("body, ids_esperados", CONTROLES_NO_ENTRAN)
def test_428h_controles_que_no_entran(
    body: str, ids_esperados: list[str], tmp_path: Path
) -> None:
    """Exclude controls that do not enumerate or do not receive the real root.

    Before: receive one negative control shape from the table.
    During: analyze it against the tracked toy motor modules.
    After: compare the exact empty selection.
    """
    _run_table(
        tmp_path,
        body,
        ids_esperados,
        "from pathlib import Path\nROOT = Path(__file__).resolve().parents[2]\n",
    )


@pytest.mark.parametrize("body, ids_esperados", LO_AJENO)
def test_428h_lo_ajeno(body: str, ids_esperados: list[str], tmp_path: Path) -> None:
    """Exclude temporary-only and copy-oriented cases.

    Before: receive one h-05 exclusion or positive copy-then-walk shape.
    During: analyze it in a tracked toy repository.
    After: compare the exact selected node-id list.
    """
    _run_table(
        tmp_path,
        body,
        ids_esperados,
        "from pathlib import Path\nROOT = Path(__file__).resolve().parents[2]\n",
    )


ID_CASES = [
    pytest.param("def test_a():\n    list(ROOT.glob('*'))", ["test_a"], id="module"),
    pytest.param(
        "class TestK:\n    def test_a(self):\n        list(ROOT.glob('*'))",
        ["TestK::test_a"],
        id="pytest-class",
    ),
    pytest.param(
        "import unittest\nclass K(unittest.TestCase):\n    def test_a(self):\n        list(ROOT.glob('*'))",
        ["K::test_a"],
        id="unittest",
    ),
    pytest.param(
        "import pytest\n@pytest.mark.parametrize('x', [1])\ndef test_a(x):\n    list(ROOT.glob('*'))",
        ["test_a"],
        id="parametrized",
    ),
    pytest.param(
        "async def test_a():\n    list(ROOT.glob('*'))", ["test_a"], id="async"
    ),
    pytest.param(
        "class Ayuda:\n    def test_a(self):\n        list(ROOT.glob('*'))",
        [],
        id="uncollected-class",
    ),
    pytest.param(
        "if True:\n    def test_a():\n        list(ROOT.glob('*'))",
        ["<file>"],
        id="inside-if",
    ),
    pytest.param(
        "class Base:\n    def test_a(self):\n        list(ROOT.glob('*'))\nclass TestK(Base):\n    pass",
        ["<file>"],
        id="inherited",
    ),
    pytest.param(
        "class TestK:\n    class TestN:\n        def test_a(self):\n            list(ROOT.glob('*'))",
        ["<file>"],
        id="nested",
    ),
    pytest.param(
        "class TestK:\n    def __init__(self):\n        pass\n    def test_a(self):\n        list(ROOT.glob('*'))",
        [],
        id="class-init",
    ),
    pytest.param("def testa():\n    list(ROOT.glob('*'))", [], id="non-test-name"),
    pytest.param(
        "@pytest.fixture\ndef test_datos():\n    return list(ROOT.glob('*'))\ndef test_a(test_datos):\n    pass",
        ["test_a"],
        id="fixture-named-test",
    ),
    pytest.param(
        "@pytest.mark.slow\n@pytest.mark.parametrize('x', [1])\ndef test_a(x):\n    list(ROOT.glob('*'))",
        ["test_a"],
        id="two-decorators",
    ),
]


CORRECTION_CASES = [
    pytest.param(
        "def test_a():\n    orden = [sys.executable, 'scripts/check_inv.py', '--root', str(ROOT)]\n    subprocess.run(orden)",
        ["test_a"],
        id="r-orden-variable",
    ),
    pytest.param(
        "ORDEN = [sys.executable, 'scripts/check_inv.py', '--root', str(ROOT)]\ndef test_a():\n    subprocess.run(ORDEN)",
        ["test_a"],
        id="r-orden-modulo",
    ),
    pytest.param(
        "def _h(tmp):\n    orden = [sys.executable, 'scripts/check_inv.py', '--root', str(ROOT), str(tmp)]\n    return subprocess.run(orden)\ndef test_a(tmp_path):\n    _h(tmp_path)",
        ["test_a"],
        id="r-orden-ayudante",
    ),
    pytest.param(
        "def test_a():\n    orden = [sys.executable, 'scripts/check_inv.py']\n    orden += ['--root', str(ROOT)]\n    subprocess.run(orden)",
        ["test_a"],
        id="r-orden-ampliada",
    ),
    pytest.param(
        "def test_a(tmp_path):\n    orden = [sys.executable, 'scripts/check_inv.py', '--root', str(tmp_path)]\n    subprocess.run(orden)",
        [],
        id="r-orden-sin-raiz",
    ),
    pytest.param(
        "from scripts import check_inv\ndef test_a():\n    args = ['--root', str(ROOT)]\n    check_inv.main(args)",
        ["test_a"],
        id="r-main-variable",
    ),
    pytest.param(
        "def test_a():\n    orden = ['git', 'ls-files']\n    subprocess.run(orden, cwd=ROOT)",
        ["test_a"],
        id="r-git-variable",
    ),
    pytest.param(
        "ORDEN = ['git', 'ls-files']\ndef test_a():\n    subprocess.run(ORDEN, cwd=ROOT)",
        ["test_a"],
        id="r-git-modulo",
    ),
    pytest.param(
        "def test_a(tmp_path):\n    orden = ['git', 'ls-files']\n    subprocess.run(orden, cwd=tmp_path)",
        [],
        id="r-git-variable-temporal",
    ),
    pytest.param(
        "import unittest\nclass K(unittest.TestCase):\n    def setUp(self):\n        self.root = ROOT\n    def test_a(self):\n        list(self.root.rglob('*'))",
        ["K::test_a"],
        id="r-self-setup",
    ),
    pytest.param(
        "class TestK:\n    def setup_method(self):\n        self.root = Path(os.environ['X'])\n    def test_a(self):\n        list(self.root.rglob('*'))",
        [],
        id="r-self-temporal",
    ),
    pytest.param(
        "class TestK:\n    BASE = ROOT / 'scripts'\n    def test_a(self):\n        list(self.BASE.rglob('*'))",
        ["TestK::test_a"],
        id="r-atributo-clase",
    ),
    pytest.param(
        "class TestK:\n    def _w(self, r):\n        return list(r.rglob('*'))\n    def test_a(self):\n        self._w(ROOT)",
        ["TestK::test_a"],
        id="r-ayudante-metodo",
    ),
    pytest.param(
        "class TestK:\n    def _w(self, r):\n        return list(r.rglob('*'))\n    def test_a(self, tmp_path):\n        self._w(tmp_path)",
        [],
        id="r-ayudante-metodo-temporal",
    ),
    pytest.param(
        "import unittest\nclass Base(unittest.TestCase):\n    pass\nclass K(Base):\n    def test_a(self):\n        list(ROOT.glob('*'))",
        ["K::test_a"],
        id="r-unittest-indirecta",
    ),
    pytest.param(
        "class Base:\n    def test_a(self):\n        list(ROOT.glob('*'))\nclass Mid(Base):\n    pass\nclass TestK(Mid):\n    pass",
        ["<file>"],
        id="r-herencia-doble",
    ),
    pytest.param(
        "class TestK:\n    def test_a(self):\n        list(ROOT.glob('*'))\nclass TestL(TestK):\n    pass",
        ["TestK::test_a", "TestL::test_a"],
        id="r-hereda-de-recogida",
    ),
    pytest.param(
        "class TestK:\n    __test__ = False\n    def test_a(self):\n        list(ROOT.glob('*'))",
        [],
        id="r-test-false",
    ),
    pytest.param(
        "def test_a():\n    list(os.walk(top=ROOT))",
        ["test_a"],
        id="r-walk-top",
    ),
    pytest.param(
        "def test_a():\n    os.scandir(path=ROOT)",
        ["test_a"],
        id="r-scandir-path",
    ),
    pytest.param(
        "from scripts import check_inv\ndef test_a(tmp_path, monkeypatch):\n    monkeypatch.setattr(check_inv, 'ROOT', tmp_path)\n    check_inv.main()",
        [],
        id="r-main-temporal",
    ),
    pytest.param(
        "class TestK:\n    def lee(self, r):\n        return list(r.rglob('*'))\n    def test_a(self, tmp_path):\n        class O:\n            def lee(self, r):\n                return r\n        O().lee(ROOT)\n        self.lee(tmp_path)",
        [],
        id="s-objeto-ajeno",
    ),
    pytest.param(
        "class TestK:\n    def otro(self):\n        root = ROOT\n        return root\n    def test_a(self):\n        list(self.root.rglob('*'))",
        [],
        id="s-local-no-es-atributo",
    ),
    pytest.param(
        "import unittest\nclass K(unittest.TestCase):\n    def setUp(self):\n        base = ROOT / 'x'\n        self.root = base\n    def test_a(self):\n        list(self.root.rglob('*'))",
        ["K::test_a"],
        id="s-ambito-del-setup",
    ),
    pytest.param(
        "class A:\n    root = ROOT\nclass TestK:\n    root = Path(os.environ['X'])\n    def test_a(self):\n        list(self.root.rglob('*'))",
        [],
        id="s-otra-clase",
    ),
    pytest.param(
        "from scripts import check_inv\nroot = Path(os.environ['X'])\ndef _h(root):\n    check_inv.check(root)\ndef test_a():\n    _h(ROOT)",
        ["test_a"],
        id="u-parametro-tapa-control",
    ),
    pytest.param(
        "repo = Path(os.environ['X'])\ndef _h(repo):\n    subprocess.run(['git', 'ls-files'], cwd=repo)\ndef test_a():\n    _h(ROOT)",
        ["test_a"],
        id="u-parametro-tapa-git",
    ),
    pytest.param(
        "from scripts import check_inv\ndef _h(root):\n    root = root or Path('x')\n    check_inv.check(root)\ndef test_a():\n    _h(ROOT)",
        ["test_a"],
        id="u-parametro-reasignado",
    ),
    pytest.param(
        "p = 'x'\ndef test_a():\n    for p in [ROOT]:\n        subprocess.run(['git', 'ls-files'], cwd=p)",
        ["test_a"],
        id="u-bucle-tapa",
    ),
    pytest.param(
        "from scripts import check_inv\nroot = ROOT\ndef _h(root):\n    check_inv.check(root)\ndef test_a(tmp_path):\n    _h(tmp_path)",
        [],
        id="u-parametro-temporal",
    ),
    pytest.param(
        "ORDEN = ['git', 'ls-files']\ndef _h(ORDEN):\n    subprocess.run(ORDEN, cwd=ROOT)\ndef test_a():\n    _h(['git', 'status'])",
        [],
        id="u-orden-tapada",
    ),
    pytest.param(
        "class TestK:\n    @staticmethod\n    def _w(r):\n        return list(r.rglob('*'))\n    def test_a(self):\n        self._w(ROOT)",
        ["TestK::test_a"],
        id="u-estatico",
    ),
    pytest.param(
        "class Base:\n    __test__ = False\n    def test_a(self):\n        list(ROOT.glob('*'))\nclass TestK(Base):\n    pass",
        [],
        id="u-test-false-heredado",
    ),
    pytest.param(
        "class TestBase:\n    __test__ = False\n    def test_a(self):\n        list(ROOT.glob('*'))\nclass TestK(TestBase):\n    __test__ = True",
        ["<file>"],
        id="u-test-true-en-la-hija",
    ),
    pytest.param(
        "from otro import TestK\nclass TestK(TestK):\n    def test_a(self):\n        list(ROOT.glob('*'))",
        ["TestK::test_a"],
        id="u-clase-con-su-mismo-nombre",
    ),
    pytest.param(
        "class TestA(TestB):\n    def test_a(self):\n        list(ROOT.glob('*'))\nclass TestB(TestA):\n    pass",
        ["TestA::test_a", "TestB::test_a"],
        id="u-clases-en-circulo",
    ),
    pytest.param(
        "class Base:\n    def __init__(self):\n        pass\n    def test_a(self):\n        list(ROOT.glob('*'))\nclass TestK(Base):\n    pass",
        [],
        id="u-init-heredado",
    ),
]


@pytest.mark.parametrize("body, ids_esperados", ID_CASES)
def test_428h_ids_y_recoleccion(
    body: str, ids_esperados: list[str], tmp_path: Path
) -> None:
    """Preserve exact pytest node-ids and conservative whole-file fallbacks.

    Before: receive one h-06 collection shape from the table.
    During: analyze it through the public recognizer.
    After: compare exact node-ids or the whole-file marker.
    """
    _run_table(
        tmp_path,
        body,
        ids_esperados,
        "from pathlib import Path\nimport pytest\nROOT = Path(__file__).resolve().parents[2]\n",
    )


@pytest.mark.parametrize("body, ids_esperados", CORRECTION_CASES)
def test_428h_correccion_lentes1(
    body: str, ids_esperados: list[str], tmp_path: Path
) -> None:
    """Cover every correction-lens recognizer case in a literal table.

    Before: receive one correction body and its expected ids, including empties.
    During: analyze it in a tracked toy repository with production-like imports.
    After: compare the exact public ids for that row.
    """
    _run_table(
        tmp_path,
        body,
        ids_esperados,
        "import sys, subprocess, os, unittest\n"
        "from pathlib import Path\nimport pytest\n"
        "ROOT = Path(__file__).resolve().parents[2]\n",
    )


def test_428h_revision_de_vias_y_fixtures(tmp_path: Path) -> None:
    """Cover reviewed setup, autouse, usefixtures, and fixture propagation cases.

    Before: use the added review cases that affect every test or only collected tests.
    During: analyze each body in an isolated tracked toy repository.
    After: compare exact node-id lists for module and class collection.
    """
    cases = (
        (
            "def setup_function(f):\n    list(ROOT.glob('*'))\ndef test_a():\n    pass",
            ["test_a", "test_vecina"],
        ),
        (
            "import pytest\nfrom pytest import fixture\n@fixture(autouse=True)\ndef fx():\n    list(ROOT.glob('*'))\ndef test_a():\n    pass",
            ["test_a", "test_vecina"],
        ),
        (
            "import pytest\n@pytest.fixture\ndef fx():\n    list(ROOT.glob('*'))\npytestmark = pytest.mark.usefixtures('fx')\ndef test_a():\n    pass",
            ["test_a", "test_vecina"],
        ),
        (
            "import pytest\n@pytest.fixture\ndef fx():\n    list(ROOT.glob('*'))\n@pytest.mark.usefixtures('fx')\nclass TestK:\n    def test_a(self):\n        pass",
            ["TestK::test_a"],
        ),
        (
            "import pytest\nclass TestK:\n    @pytest.fixture(autouse=True)\n    def fx(self):\n        list(ROOT.glob('*'))\n    def test_a(self):\n        pass",
            ["TestK::test_a"],
        ),
        (
            "import shutil\ndef _m(t):\n    for f in ROOT.glob('*'):\n        shutil.copy2(f, t)\n@pytest.fixture(autouse=True)\ndef fx(tmp_path):\n    _m(tmp_path)\ndef test_a():\n    pass",
            [],
        ),
    )
    for number, (body, ids_esperados) in enumerate(cases):
        _run_table(
            tmp_path / f"case_{number}",
            body,
            ids_esperados,
            "from pathlib import Path\nimport pytest\nROOT = Path(__file__).resolve().parents[2]\n",
        )


def test_428h_revision_de_controles(tmp_path: Path) -> None:
    """Cover reviewed cyclic controls and a same-named enumerating module.

    Before: prepare each added review control case.
    During: analyze it in an isolated tracked toy repository.
    After: compare the exact selected node-id list.
    """
    cases = (
        (
            "from scripts import check_ida\ndef test_a():\n    check_ida.check(ROOT)",
            ["test_a"],
        ),
        (
            "from scripts import check_ida, check_vuelta\ndef test_b():\n    check_ida.nada(ROOT)\ndef test_a():\n    check_vuelta.check(ROOT)",
            ["test_a"],
        ),
        (
            "from scripts import check_doble\ndef test_a():\n    check_doble.check(ROOT)",
            ["test_a"],
        ),
    )
    for number, (body, ids_esperados) in enumerate(cases):
        _run_table(
            tmp_path / f"case_{number}",
            body,
            ids_esperados,
            "from pathlib import Path\nROOT = Path(__file__).resolve().parents[2]\n",
        )


def test_428h_ids_de_fichero_ilegible_y_exclusiones(tmp_path: Path) -> None:
    """Select eligible malformed files whole and exclude eval and fixture paths.

    Before: prepare syntax, byte, eval, and fixture files.
    During: run the public recognizer over each tracked toy checkout.
    After: compare exact file-level or empty results.
    """
    syntax = _repo(tmp_path / "syntax", "def test_a(:\n", "tests/unit/test_syntax.py")
    assert find_repo_walking_tests(syntax, ["tests/unit/test_syntax.py"]) == [
        "tests/unit/test_syntax.py"
    ]
    invalid = _repo(
        tmp_path / "bytes",
        b"def test_a():\n    return b'\xff'\n",
        "tests/unit/test_bytes.py",
    )
    assert find_repo_walking_tests(invalid, ["tests/unit/test_bytes.py"]) == [
        "tests/unit/test_bytes.py"
    ]
    for number, relative in enumerate(
        ("tests/evals/test_eval.py", "tests/fixtures/test_fixture.py")
    ):
        repo = _repo(
            tmp_path / f"excluded_{number}",
            "from pathlib import Path\nROOT = Path(__file__).resolve().parents[2]\ndef test_a():\n    list(ROOT.glob('*'))",
            relative,
        )
        assert find_repo_walking_tests(repo, [relative]) == []


def test_428h_fallo_git_es_explicito(tmp_path: Path) -> None:
    """A Git listing failure raises its diagnostic instead of returning empty.

    Before: point the API at a path outside any checkout.
    During: request repository-walking recognition.
    After: raise RuntimeError with the Git listing diagnostic.
    """
    with pytest.raises(RuntimeError, match="cannot list motor files with git"):
        find_repo_walking_tests(tmp_path / "missing", [])


def test_428h_fallo_modulo_motor_es_explicito(tmp_path: Path) -> None:
    """A malformed motor module raises RuntimeError naming its path.

    Before: add a malformed check module to a tracked toy checkout.
    During: request recognition of a test importing that module.
    After: assert the failure includes the motor module path.
    """
    repo = _repo(
        tmp_path,
        "from pathlib import Path\nROOT = Path(__file__).resolve().parents[2]\nfrom scripts import check_roto\ndef test_a():\n    check_roto.check(ROOT)",
    )
    broken = repo / "scripts/check_roto.py"
    broken.write_text("def check(:\n", encoding="utf-8")
    _git(repo, "add", ".")
    with pytest.raises(RuntimeError, match=r"check_roto\.py"):
        find_repo_walking_tests(repo, ["tests/unit/test_j.py"])
