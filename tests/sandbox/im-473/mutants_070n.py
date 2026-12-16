"""Mutantes desechables para WOT-2026-070n (IM-473, FASE 2/3).

Vive en tests/sandbox/im-473/ (temporal del IM, SIN commitear). Monta un motor
sintetico git-init'd, EXACTAMENTE como el fixture `fake_motor` de
tests/unit/test_check_distribution_agnostic.py, en el TEMP real del sistema
(nunca dentro del arbol real), para no arriesgar el arbol real.
"""
from __future__ import annotations

import importlib.util
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SPEC = importlib.util.spec_from_file_location(
    "check_distribution_agnostic", ROOT / "scripts" / "check_distribution_agnostic.py"
)
cda = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(cda)


def _git(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=str(root), capture_output=True, text=True, timeout=30)


def _wb(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.replace("\r\n", "\n").encode("utf-8"))


def _commit_all(root: Path) -> None:
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "x")


def _onerror(func, p, _exc):
    Path(p).chmod(stat.S_IWRITE)
    func(p)


def make_motor(tag: str) -> Path:
    base = Path(tempfile.gettempdir()) / f"cda_mut_{tag}"
    if base.exists():
        shutil.rmtree(base, onerror=_onerror)
    base.mkdir(parents=True)
    _git(base, "init", "-q")
    _git(base, "config", "user.email", "t@t.t")
    _git(base, "config", "user.name", "t")
    return base


def _policy(needles: dict, allowlist: list | None = None) -> dict:
    return {"needles": needles, "allowlist": allowlist or []}


results: list[str] = []


# --------------------------------------------------------------------- MUTANTE A/B
motor = make_motor("ab")
_wb(motor / "MANIFEST.distribute", "AGENTS.md\n")
_wb(motor / "AGENTS.md", "clean\n")
_wb(motor / "tests" / "test_machine_path.py", "path C:\\Users\\fixture\n")
_commit_all(motor)

policy = _policy({"user_profile_root": {"pattern": r"C:[\\/]Users"}})

code_real, lines_real = cda.audit(motor, policy)
caught_real = code_real == 1 and any("tests/test_machine_path.py" in ln for ln in lines_real)
results.append(f"[A] implementacion REAL sobre fixture plantada: rc={code_real} atrapa={caught_real}")

_orig = cda.build_tests_denominator
cda.build_tests_denominator = lambda root: ([], None)
try:
    code_mut, lines_mut = cda.audit(motor, policy)
finally:
    cda.build_tests_denominator = _orig
caught_mut = code_mut == 1 and any("tests/test_machine_path.py" in ln for ln in lines_mut)
publishes_mut = any("tests/:" in ln for ln in lines_mut)
results.append(
    f"[A] MUTANTE (build_tests_denominator->vacio) sobre la MISMA fixture: "
    f"rc={code_mut} atrapa={caught_mut} publica_tests={publishes_mut}"
)
results.append(
    f"[A] VEREDICTO: mutante MATADO = {caught_real and not caught_mut}"
)

motor2 = make_motor("b")
_wb(motor2 / "MANIFEST.distribute", "AGENTS.md\n")
_wb(motor2 / "AGENTS.md", "clean\n")
_wb(motor2 / "tests" / "test_clean.py", "clean\n")
_commit_all(motor2)
cda.build_tests_denominator = lambda root: ([], None)
try:
    _, lines_b_mut = cda.audit(motor2, _policy({}))
finally:
    cda.build_tests_denominator = _orig
_, lines_b_real = cda.audit(motor2, _policy({}))
publishes_real = any("tests/: 1 ficheros" in ln for ln in lines_b_real)
publishes_after_mut = any("tests/: 1 ficheros" in ln for ln in lines_b_mut)
results.append(
    f"[B] DoD(b) publica conteo tests/: real={publishes_real} "
    f"tras-mutante={publishes_after_mut} -> mutante MATADO = {publishes_real and not publishes_after_mut}"
)


# --------------------------------------------------------------------- MUTANTE C
motor3 = make_motor("c")
_wb(motor3 / "MANIFEST.distribute", "AGENTS.md\n")
_wb(motor3 / "AGENTS.md", "clean\n")
original_line = "ruta de ejemplo C:\\Users\\alice\\demo\n"
_wb(motor3 / "tests" / "test_meta_mencion.py", original_line)
_commit_all(motor3)

allow = [
    {
        "file": "tests/test_meta_mencion.py",
        "match": "ruta de ejemplo C:\\Users\\alice\\demo",
        "needle": "user_profile_root",
        "reason": "meta-mencion de ejemplo (sintetico, mutante C)",
    }
]
policy_c = _policy({"user_profile_root": {"pattern": r"C:[\\/]Users"}}, allow)

code_c1, lines_c1 = cda.audit(motor3, policy_c)
results.append(f"[C] ANTES de la deriva (texto identico): rc={code_c1} (esperado 0)")

_wb(motor3 / "tests" / "test_meta_mencion.py", "# comentario nuevo\n" + original_line.replace("alice", "bob"))
_commit_all(motor3)
code_c2, lines_c2 = cda.audit(motor3, policy_c)
stale_detected = code_c2 == 1 and any("STALE" in ln for ln in lines_c2)
unexempt_detected = any("tests/test_meta_mencion.py" in ln and "bob" in ln for ln in lines_c2)
results.append(
    f"[C] DESPUES de la deriva (texto editado 'alice'->'bob'): rc={code_c2} "
    f"stale_detectado={stale_detected} nueva_fuga_sin_eximir={unexempt_detected}"
)
results.append(
    f"[C] VEREDICTO: mutante MATADO = {code_c1 == 0 and stale_detected}"
)

for r in results:
    print(r)

for tag in ("ab", "b", "c"):
    shutil.rmtree(Path(tempfile.gettempdir()) / f"cda_mut_{tag}", onerror=_onerror)
