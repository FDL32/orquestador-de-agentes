"""Matrix for the post-cut P13 retro guard.

Before: each fixture creates real Git repositories and real ensemble evidence.
During: the matrix mutates one contract property at a time.
After: every mechanism row has a positive or negative assertion tied to its
       controlling branch.
"""

# ruff: noqa: I001

from __future__ import annotations

import ast
import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
FLIGHT = SCRIPTS / "flight"
if str(FLIGHT) not in sys.path:
    sys.path.insert(0, str(FLIGHT))

import check_retro_p13 as retro  # noqa: E402
import check_loop_execution as cle  # noqa: E402
import ensemble_dispatch as ed  # noqa: E402


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "flight" / "check_retro_p13.py"


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args], cwd=root, text=True, capture_output=True, check=True
    )


def _repo(root: Path, seed: str) -> tuple[Path, str]:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q", "--initial-branch=main", str(root))
    _git(root, "config", "user.email", "test@example.invalid")
    _git(root, "config", "user.name", "P13")
    (root / "seed.txt").write_text(seed, encoding="utf-8")
    _git(root, "add", "seed.txt")
    _git(root, "commit", "-qm", seed)
    return root, _git(root, "rev-parse", "HEAD").stdout.strip()


def _commit(root: Path, value: str) -> str:
    (root / "seed.txt").write_text(value, encoding="utf-8")
    _git(root, "add", "seed.txt")
    _git(root, "commit", "-qm", value)
    return _git(root, "rev-parse", "HEAD").stdout.strip()


def _copy_motor_runtime(root: Path) -> None:
    """Copy only the production import closure into a temporary motor repo."""

    for package in ("runtime", "bus"):
        shutil.copytree(ROOT / package, root / package, dirs_exist_ok=True)
    files = (
        "scripts/check_loop_execution.py",
        "scripts/ensemble_dispatch.py",
        "scripts/filter_lens_output.py",
        "scripts/prefix_resolver.py",
        "scripts/__init__.py",
        "scripts/flight/__init__.py",
        "scripts/flight/verify_user_authorization.py",
        ".agent/agents_config.py",
        ".agent/config/agents.json",
        "runtime/__init__.py",
        "runtime/project_root.py",
        "runtime/motor_link.py",
        "runtime/ui_state_projector.py",
        "bus/__init__.py",
        "bus/redact.py",
        "bus/subprocess_env.py",
    )
    for relative in files:
        source = ROOT / relative
        if not source.is_file():
            continue
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)


def _round(
    dest: Path,
    sha: str,
    nonce: str,
    backend: str,
    *,
    loop_id: str | None = None,
    ticket: str | None = "RETRO-P13-p13",
) -> None:
    row = {
        "event": "ronda",
        "commit_sha": sha,
        "backend_key": backend,
        "challenge_nonce": nonce,
        "ts": "2099-01-01T00:00:00+00:00",
        "nivel_gate_version": cle.LEVEL_GATE_VERSION,
        "uso": "U4",
        "nivel_max_uso": "medio",
        "nivel_clave": "medio",
        "peticion": None,
        "techo": 7000,
    }
    if loop_id is not None:
        row["loop_id"] = loop_id
    if ticket is not None:
        row["ticket"] = ticket
    ed.append_scorecard(dest, row)


def _fixture(tmp_path: Path, *, target_backends: tuple[str, ...] = ("BA10", "BA11")):
    motor, motor_sha = _repo(tmp_path / "motor", "motor-a")
    destino, destino_sha = _repo(tmp_path / "destino", "destino-b")
    _copy_motor_runtime(motor)
    nonce, _ = ed.emit_nonce(
        destino,
        commit_sha=motor_sha,
        loop_id="P13-FIXTURE",
        issuer_role="orchestrator",
        issuer_backend_key="BA01",
    )
    for backend in target_backends:
        _round(destino, motor_sha, nonce, backend)
    return motor, destino, motor_sha, destino_sha, nonce


def _emit(motor: Path, destino: Path, nonce: str, *, entries: int = 1) -> str:
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            str(SCRIPT),
            "--emit-template",
            "--project-root",
            str(destino),
            "--motor-root",
            str(motor),
            "--co",
            "CO-382",
            "--date",
            "2026-12-21",
            "--nonce",
            nonce,
            "--pipeline",
            "p13",
            "--entries",
            str(entries),
        ],
        cwd=ROOT.parent,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def _log(destino: Path, text: str, *, name: str = "vuelo-test") -> Path:
    path = (
        destino
        / ".agent"
        / "runtime"
        / "flight"
        / name
        / "diseno"
        / "BITACORA_KAIZEN_vuelo24h.md"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _old_section() -> str:
    return (
        "## RETRO POR PIPELINE (P13; CO-340, 2026-11-01)\n"
        + "\n".join(f"### E{i}" for i in range(6))
        + "\n"
    )


def _run_direct(
    monkeypatch,
    motor: Path,
    destino: Path,
    bitacora: Path | None,
    pipeline: str = "p13",
    *,
    load_loop: bool = True,
):
    if load_loop:
        monkeypatch.setattr(retro, "_load_loop_execution", lambda _root: cle)
    args = [
        "--project-root",
        str(destino),
        "--motor-root",
        str(motor),
        "--pipeline",
        pipeline,
    ]
    if bitacora is not None:
        args.extend(["--bitacora", str(bitacora)])
    rc = retro.main(args)
    return rc


def _improvisacion(*body: str, title: str = "### K-1 DESVIACION uno") -> str:
    return "\n".join((title, "- Hecho: x", *body, ""))


def _corte(out: list[str]) -> list[str]:
    return [line for line in out if line.startswith(("HEAD_AT_RETRO ", "K_CUT "))]


def _backlogs(destino: Path) -> None:
    backlog = destino / ".agent" / "collaboration" / "backlog.md"
    backlog.parent.mkdir(parents=True, exist_ok=True)
    backlog.write_text(
        "| Media | WOT-2026-901a | menciona WOT-2026-902b | x | pending | - | - | - |\n",
        encoding="utf-8",
    )
    archived = destino / ".agent" / "collaboration" / "_archive" / "backlog_done.md"
    archived.parent.mkdir(parents=True, exist_ok=True)
    archived.write_text(
        "| Media | WOT-2026-903c | hecho | x | completed | - | - | - |\n",
        encoding="utf-8",
    )


@pytest.mark.parametrize(
    "case, ref, detail",
    [
        ("sin_ref", "", "referencia no valida: vacia"),
        ("texto_libre", "(ficha 402a)", "referencia no valida: (ficha 402a)"),
        (
            "commit_inexistente",
            "commit:" + "0" * 40,
            "commit:" + "0" * 40 + " no existe en motor ni en destino",
        ),
        (
            "commit_otra_rama",
            None,
            None,
        ),
        (
            "ticket_ausente",
            "ticket:WOT-2026-999z",
            "ticket:WOT-2026-999z sin fila en el backlog",
        ),
        (
            "ticket_solo_mencionado",
            "ticket:WOT-2026-902b",
            "ticket:WOT-2026-902b sin fila en el backlog",
        ),
    ],
    ids=[
        "sin_ref",
        "texto_libre",
        "commit_inexistente",
        "commit_otra_rama",
        "ticket_ausente",
        "ticket_solo_mencionado",
    ],
)
def test_promover_sin_integrar_ni_fichar_bloquea_k(
    tmp_path, monkeypatch, capsys, case, ref, detail
):
    motor, destino, _motor_sha, _destino_sha, nonce = _fixture(tmp_path)
    retro_text = _emit(motor, destino, nonce)
    _backlogs(destino)
    if case == "commit_otra_rama":
        _git(motor, "checkout", "-qb", "side")
        side_sha = _commit(motor, "side-only")
        _git(motor, "checkout", "main")
        ref = f"commit:{side_sha}"
        detail = f"{ref} no es ancestro de HEAD"
    assert ref is not None
    if case == "sin_ref":
        destination = "Destino: PROMOVER"
    else:
        destination = f"Destino: PROMOVER {ref}"
    bitacora = _log(destino, _improvisacion(destination) + retro_text)

    rc = _run_direct(monkeypatch, motor, destino, bitacora)
    out = capsys.readouterr().out.splitlines()
    assert rc == 1
    assert [line for line in out if line.startswith("FAIL: ")] == [
        f"FAIL: PROMOVER sin integrar ni fichar: K-1 DESVIACION uno ({detail})"
    ]
    assert _corte(out) == []
    assert any(line == "VERDICT: FAIL" for line in out)


@pytest.mark.parametrize(
    "case",
    ["commit_motor", "commit_destino", "ticket_vivo", "ticket_archivado"],
    ids=["commit_motor", "commit_destino", "ticket_vivo", "ticket_archivado"],
)
def test_promover_integrado_o_fichado_es_verde(tmp_path, monkeypatch, capsys, case):
    motor, destino, motor_sha, destino_sha, nonce = _fixture(tmp_path)
    retro_text = _emit(motor, destino, nonce)
    _backlogs(destino)
    if case == "commit_motor":
        ref = f"commit:{motor_sha[:12]}"
        _commit(motor, "motor-after-retro")
        detail = f"{ref} integrado en motor"
    elif case == "commit_destino":
        ref = f"commit:{destino_sha[:12]}"
        _commit(destino, "destino-after-retro")
        detail = f"{ref} integrado en destino"
    elif case == "ticket_vivo":
        ref = "ticket:WOT-2026-901a"
        detail = f"{ref} con fila en el backlog"
    else:
        ref = "ticket:WOT-2026-903c"
        detail = f"{ref} con fila en el backlog"
    bitacora = _log(destino, _improvisacion(f"Destino: PROMOVER {ref}") + retro_text)

    rc = _run_direct(monkeypatch, motor, destino, bitacora)
    out = capsys.readouterr().out.splitlines()
    assert rc == 0
    assert [line for line in out if line.startswith("FAIL: ")] == []
    assert len(_corte(out)) == 2
    assert any(line == f"DESTINO: K-1 DESVIACION uno: {detail}" for line in out)


def test_entrada_sin_destino_es_caduca(tmp_path, monkeypatch, capsys):
    motor, destino, _motor_sha, _destino_sha, nonce = _fixture(tmp_path)
    _backlogs(destino)
    retro_text = _emit(motor, destino, nonce)
    text = (
        _improvisacion("Destino: PROMOVER ticket:WOT-2026-901a")
        + _improvisacion("Destino: CADUCA", title="### K-2 DESVIACION dos")
        + "### Otras\n- K-3 DESVIACION tres\n"
        + retro_text
    )
    bitacora = _log(destino, text)

    rc = _run_direct(monkeypatch, motor, destino, bitacora)
    out = capsys.readouterr().out.splitlines()
    assert rc == 0
    assert [line for line in out if line.startswith("FAIL: ")] == []
    assert len(_corte(out)) == 2
    assert any(line == "DESTINO: 1 evaluadas; 2 no bloqueantes" for line in out)


def test_caduca_y_destino_mal_escrito_no_bloquean(tmp_path, monkeypatch, capsys):
    motor, destino, _motor_sha, _destino_sha, nonce = _fixture(tmp_path)
    retro_text = _emit(motor, destino, nonce)
    text = (
        _improvisacion("Destino: CADUCA")
        + _improvisacion("- Hecho: y", title="### K-2 DESVIACION dos")
        + _improvisacion(
            "Destino: promover ticket:WOT-2026-999z", title="### K-3 DESVIACION tres"
        )
        + _improvisacion(
            "Destino: PROMOVERX ticket:WOT-2026-999z", title="### K-4 DESVIACION cuatro"
        )
        + retro_text
    )
    bitacora = _log(destino, text)

    rc = _run_direct(monkeypatch, motor, destino, bitacora)
    out = capsys.readouterr().out.splitlines()
    assert rc == 0
    assert [line for line in out if line.startswith("FAIL: ")] == []
    assert len(_corte(out)) == 2
    assert any(line == "DESTINO: 0 evaluadas; 4 no bloqueantes" for line in out)


def test_sin_improvisaciones_la_salida_no_cambia(tmp_path, monkeypatch, capsys):
    motor, destino, _motor_sha, _destino_sha, nonce = _fixture(tmp_path)
    retro_text = _emit(motor, destino, nonce)
    bitacora = _log(destino, retro_text)
    rc_without = _run_direct(monkeypatch, motor, destino, bitacora)
    without_entry = capsys.readouterr().out
    assert rc_without == 0

    _log(destino, "- K-0 otra cosa. destino: PROMOVER (texto)\n" + retro_text)
    rc_with = _run_direct(monkeypatch, motor, destino, bitacora)
    with_entry = capsys.readouterr().out
    assert rc_with == 0
    assert with_entry == without_entry
    assert "DESTINO:" not in with_entry


def test_destino_no_tapa_los_criterios_previos(tmp_path, monkeypatch, capsys):
    motor, destino, _motor_sha, _destino_sha, nonce = _fixture(tmp_path)
    _backlogs(destino)
    retro_text = _emit(motor, destino, nonce)
    retro_without_decision = (
        "\n".join(
            line
            for line in retro_text.splitlines()
            if not line.startswith(retro.DECISION_LINE_PREFIX)
        )
        + "\n"
    )
    bitacora = _log(
        destino,
        _improvisacion("Destino: PROMOVER ticket:WOT-2026-901a")
        + retro_without_decision,
    )

    rc = _run_direct(monkeypatch, motor, destino, bitacora)
    out = capsys.readouterr().out.splitlines()
    assert rc == 1
    assert [line for line in out if line.startswith("FAIL: ")] == [
        "FAIL: entrada sin Decision: E1 (<titulo>)"
    ]
    assert _corte(out) == []


@pytest.mark.parametrize(
    "case",
    ["vineta", "tras_la_retro", "fuera_de_la_entrada"],
    ids=["vineta", "tras_la_retro", "fuera_de_la_entrada"],
)
def test_destino_reconoce_las_formas_de_entrada(tmp_path, monkeypatch, capsys, case):
    motor, destino, _motor_sha, _destino_sha, nonce = _fixture(tmp_path)
    retro_text = _emit(motor, destino, nonce)
    destination = "- Destino: PROMOVER ticket:WOT-2026-999z"
    if case == "vineta":
        text = "### Otras\n- K-4 DESVIACION cuatro\n" + destination + "\n" + retro_text
    elif case == "tras_la_retro":
        text = retro_text + _improvisacion(destination, title="## K-5 DESVIACION cinco")
    else:
        text = retro_text + (
            "- K-4 DESVIACION cuatro\n- otra nota\n" + destination + "\n"
        )
    bitacora = _log(destino, text)

    rc = _run_direct(monkeypatch, motor, destino, bitacora)
    out = capsys.readouterr().out.splitlines()
    if case == "fuera_de_la_entrada":
        assert rc == 0
        assert [line for line in out if line.startswith("FAIL: ")] == []
        assert len(_corte(out)) == 2
    else:
        assert rc == 1
        assert [line for line in out if line.startswith("FAIL: ")] == [
            "FAIL: PROMOVER sin integrar ni fichar: "
            f"K-{4 if case == 'vineta' else 5} DESVIACION "
            f"{'cuatro' if case == 'vineta' else 'cinco'} "
            "(ticket:WOT-2026-999z sin fila en el backlog)"
        ]
        assert _corte(out) == []


def test_destino_salida_solo_ascii(tmp_path, monkeypatch, capsys):
    motor, destino, _motor_sha, _destino_sha, nonce = _fixture(tmp_path)
    _backlogs(destino)
    retro_text = _emit(motor, destino, nonce)
    text = (
        _improvisacion(
            "Destino: PROMOVER ticket:WOT-2026-901a",
            title="### K-6 DESVIACION \u2192 buena",
        )
        + _improvisacion(
            "Destino: PROMOVER ticket:WOT-2026-999z",
            title="### K-7 DESVIACION \u2192 mala",
        )
        + retro_text
    )
    bitacora = _log(destino, text)

    rc = _run_direct(monkeypatch, motor, destino, bitacora)
    out = capsys.readouterr().out
    assert rc == 1
    assert out.isascii()
    assert "DESTINO: K-6 DESVIACION \\u2192 buena: " in out
    assert "FAIL: PROMOVER sin integrar ni fichar: K-7 DESVIACION \\u2192 mala (" in out


def _eq_motor(tmp_path) -> tuple[Path, Path, str, str]:
    motor, _base = _repo(tmp_path / "motor", "WOT-2026-901a: base")
    base = _git(motor, "rev-parse", "HEAD").stdout.strip()
    _git(motor, "checkout", "-qb", "s", base)
    (motor / "change.txt").write_text("new\n", encoding="utf-8")
    _git(motor, "add", "change.txt")
    _git(motor, "commit", "-qm", "WOT-2026-777a: cambio")
    source = _git(motor, "rev-parse", "HEAD").stdout.strip()
    _git(motor, "checkout", "-q", "main")
    (motor / "other.txt").write_text("other\n", encoding="utf-8")
    _git(motor, "add", "other.txt")
    _git(motor, "commit", "-qm", "WOT-2026-902b: otro")
    branch_base = _git(motor, "rev-parse", "HEAD").stdout.strip()
    _git(motor, "checkout", "-q", "-B", "candidate", branch_base)
    _git(motor, "cherry-pick", source)
    target = _git(motor, "rev-parse", "HEAD").stdout.strip()
    destino, _destino_sha = _repo(tmp_path / "destino", "destino")
    _copy_motor_runtime(motor)
    return motor, destino, source, target


def _eq_emit(dest: Path, sha: str, loop: str) -> str:
    nonce, _created = ed.emit_nonce(
        dest,
        commit_sha=sha,
        loop_id=loop,
        issuer_role="orchestrator",
        issuer_backend_key="BA01",
    )
    return nonce


def test_246e_e05_p13_verde_imprime_la_equivalencia(tmp_path, capsys):
    motor, destino, source, target = _eq_motor(tmp_path)
    nonce = _eq_emit(destino, source, "UNI-2")
    _round(destino, source, nonce, "BA10", loop_id="UNI-2")
    _round(destino, source, nonce, "BA11", loop_id="UNI-2")
    path = _log(destino, _old_section() + _emit(motor, destino, nonce))
    assert _run_direct(None, motor, destino, path, load_loop=False) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines.count(f"EQUIVALENCIA {target} <- {source}: BA10") == 1
    assert lines.count(f"EQUIVALENCIA {target} <- {source}: BA11") == 1
    assert next(line for line in reversed(lines) if line.strip()) == "VERDICT: GREEN"


def test_246e_e05_p13_rojo_imprime_la_equivalencia(tmp_path, capsys):
    motor, destino, source, target = _eq_motor(tmp_path)
    nonce = _eq_emit(destino, source, "UNI-2")
    _round(destino, source, nonce, "BA10", loop_id="UNI-2")
    path = _log(destino, _old_section() + _emit(motor, destino, nonce))
    assert _run_direct(None, motor, destino, path, load_loop=False) == 1
    lines = capsys.readouterr().out.splitlines()
    assert f"EQUIVALENCIA {target} <- {source}: BA10" in lines
    assert "1/2 lentes distintas" in "\n".join(lines)
    assert next(line for line in reversed(lines) if line.strip()) == "VERDICT: FAIL"


def test_246e_e06_p13_dos_loops_no_cuentan(tmp_path, capsys):
    motor, destino, source, _target = _eq_motor(tmp_path)
    nonce = _eq_emit(destino, source, "UNI-2")
    _round(destino, source, nonce, "BA10", loop_id="UNI-2")
    _round(destino, source, nonce, "BA11", loop_id="UNI-2")
    other_nonce = _eq_emit(destino, source, "OTRO")
    _round(destino, source, other_nonce, "BA12", loop_id="OTRO")
    path = _log(destino, _old_section() + _emit(motor, destino, nonce))
    assert _run_direct(None, motor, destino, path, load_loop=False) == 1
    lines = capsys.readouterr().out.splitlines()
    assert not any("EQUIVALENCIA" in line for line in lines)


@pytest.mark.parametrize("backends", [("BA10", "BA11"), ("BA10",)], ids=["dos", "una"])
def test_246e_e06_p13_igual_que_emitida_sobre_t(tmp_path, capsys, backends):
    motor_s, destino_s, source_s, _target_s = _eq_motor(tmp_path / "s")
    nonce_s = _eq_emit(destino_s, source_s, "UNI-2")
    for backend in backends:
        _round(destino_s, source_s, nonce_s, backend, loop_id="UNI-2")
    path_s = _log(destino_s, _old_section() + _emit(motor_s, destino_s, nonce_s))
    rc_s = _run_direct(None, motor_s, destino_s, path_s, load_loop=False)
    output_s = capsys.readouterr().out.splitlines()

    motor_t, destino_t, _source_t, target_t = _eq_motor(tmp_path / "t")
    nonce_t = _eq_emit(destino_t, target_t, "UNI-2")
    for backend in backends:
        _round(destino_t, target_t, nonce_t, backend, loop_id="UNI-2")
    path_t = _log(destino_t, _old_section() + _emit(motor_t, destino_t, nonce_t))
    rc_t = _run_direct(None, motor_t, destino_t, path_t, load_loop=False)
    output_t = capsys.readouterr().out.splitlines()

    def verdict_lines(lines):
        return [
            line
            for line in lines
            if line.startswith("FAIL:") or line.startswith("VERDICT:")
        ]

    assert rc_s == rc_t
    assert verdict_lines(output_s) == verdict_lines(output_t)


def test_246e_p13_solo_nombra_el_nonce_de_la_retro(tmp_path, capsys):
    motor, destino, source, target = _eq_motor(tmp_path)
    nonce_one = _eq_emit(destino, source, "UNI-2")
    _round(destino, source, nonce_one, "BA10", loop_id="UNI-2")
    nonce_two = _eq_emit(destino, source, "UNI-2")
    _round(destino, source, nonce_two, "BA11", loop_id="UNI-2")
    _round(destino, source, nonce_two, "BA12", loop_id="UNI-2")
    path = _log(destino, _old_section() + _emit(motor, destino, nonce_one))
    assert _run_direct(None, motor, destino, path, load_loop=False) == 1
    lines = capsys.readouterr().out.splitlines()
    assert f"EQUIVALENCIA {target} <- {source}: BA10" in lines
    assert not any(
        f"EQUIVALENCIA {target} <- {source}: {backend}" in lines
        for backend in ("BA11", "BA12")
    )


def test_246e_p13_sin_equivalencia_no_la_nombra(tmp_path, capsys):
    motor, destino, _source, target = _eq_motor(tmp_path)
    nonce = _eq_emit(destino, target, "UNI-2")
    _round(destino, target, nonce, "BA10", loop_id="UNI-2")
    _round(destino, target, nonce, "BA11", loop_id="UNI-2")
    path = _log(destino, _old_section() + _emit(motor, destino, nonce))
    assert _run_direct(None, motor, destino, path, load_loop=False) == 0
    lines = capsys.readouterr().out.splitlines()
    assert not any("EQUIVALENCIA" in line for line in lines)


def test_246e_p13_motor_sin_equivalentes_no_falla(tmp_path, monkeypatch, capsys):
    motor, destino, _source, target = _eq_motor(tmp_path)
    nonce = _eq_emit(destino, target, "UNI-2")
    _round(destino, target, nonce, "BA10", loop_id="UNI-2")
    _round(destino, target, nonce, "BA11", loop_id="UNI-2")
    path = _log(destino, _old_section() + _emit(motor, destino, nonce))

    class LoopModule:
        _read_scorecard = staticmethod(cle._read_scorecard)

        def audit(self, *args, **kwargs):
            verdicts = cle.audit(*args, **kwargs)
            return [
                {key: value for key, value in verdict.items() if key != "equivalentes"}
                for verdict in verdicts
            ]

    monkeypatch.setattr(retro, "_load_loop_execution", lambda _root: LoopModule())
    assert _run_direct(monkeypatch, motor, destino, path, load_loop=False) == 0
    lines = capsys.readouterr().out.splitlines()
    assert next(line for line in reversed(lines) if line.strip()) == "VERDICT: GREEN"


def _state(destino: Path, pipeline: str, data: dict) -> Path:
    path = destino / ".agent" / "runtime" / "pipeline_close" / pipeline / "state.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_m01_round_trip_uses_literal_template_and_ignores_old_retro(
    tmp_path, monkeypatch, capsys
):
    motor, dest, motor_sha, dest_sha, nonce = _fixture(tmp_path)
    generated = _emit(motor, dest, nonce)
    assert "<hex32>" not in generated
    path = _log(dest, _old_section() + generated)
    assert _run_direct(monkeypatch, motor, dest, path) == 0
    out = capsys.readouterr().out
    assert "VERDICT: GREEN" in out
    assert f"HEAD_AT_RETRO motor={motor_sha} destino={dest_sha}" in out
    assert "K-DELTA: sin pendientes" in out


@pytest.mark.parametrize(
    ("name", "mutate", "expected"),
    [
        (
            "marker_missing",
            lambda lines: [line for line in lines if line != retro.MARKER_LINE],
            "sin corte declarado",
        ),
        (
            "marker_after",
            lambda lines: [*lines[:1], retro.MARKER_LINE + " extra", *lines[1:]],
            "marcador alterado",
        ),
        (
            "nonce_missing",
            lambda lines: [line for line in lines if not line.startswith("- Nonce:")],
            "nonce ausente",
        ),
        (
            "nonce_duplicate",
            lambda lines: [*lines, retro.NONCE_FMT.format(nonce="0" * 32)],
            "nonce duplicado",
        ),
        (
            "decision_missing",
            lambda lines: [
                line for line in lines if not line.startswith("- Decision:")
            ],
            "entrada sin Decision",
        ),
        (
            "closure_missing",
            lambda lines: [line for line in lines if line != retro.CIERRE_HEADING],
            "cierre ausente",
        ),
        (
            "closure_duplicate",
            lambda lines: [*lines, retro.CIERRE_HEADING],
            "cierre duplicado",
        ),
    ],
)
def test_m02_one_mutation_one_failure(
    tmp_path, monkeypatch, capsys, name, mutate, expected
):
    motor, dest, _motor_sha, _dest_sha, nonce = _fixture(tmp_path)
    lines = _emit(motor, dest, nonce).splitlines()
    mutated = "\n".join(mutate(lines)) + "\n"
    path = _log(dest, mutated)
    assert _run_direct(monkeypatch, motor, dest, path) == 1
    assert expected in capsys.readouterr().out
    if name == "marker_after":
        before = (
            _old_section() + retro.MARKER_LINE + " extra\n" + _emit(motor, dest, nonce)
        )
        path = _log(dest, before, name="before-marker")
        assert _run_direct(monkeypatch, motor, dest, path) == 0


@pytest.mark.parametrize(
    "text", [retro.MARKER_LINE + "\ntexto\n", retro.MARKER_LINE + "\n"]
)
def test_m03_marker_without_immediate_retro(tmp_path, monkeypatch, capsys, text):
    motor, dest, _motor_sha, _dest_sha, _nonce = _fixture(tmp_path)
    path = _log(dest, text)
    assert _run_direct(monkeypatch, motor, dest, path) == 1
    assert "marcador sin retro inmediatamente despues" in capsys.readouterr().out


def test_m04_state_is_read_without_head_remeasurement_and_is_immutable(
    tmp_path, monkeypatch, capsys
):
    motor, dest, motor_sha, dest_sha, nonce = _fixture(tmp_path)
    path = _log(dest, _emit(motor, dest, nonce))
    state_path = _state(
        dest,
        "p13",
        {
            "head_at_retro": {"motor": motor_sha, "destino": dest_sha},
            "pending_k_failures": [],
        },
    )
    before = hashlib.sha256(state_path.read_bytes()).digest()
    _commit(motor, "motor-new")
    _commit(dest, "destino-new")
    assert _run_direct(monkeypatch, motor, dest, path) == 0
    assert hashlib.sha256(state_path.read_bytes()).digest() == before
    assert "VERDICT: GREEN" in capsys.readouterr().out

    _state(
        dest,
        "p13",
        {"head_at_retro": {"motor": None, "destino": None}, "pending_k_failures": []},
    )
    invalid = _log(dest, _emit(motor, dest, nonce), name="invalid-sha")
    current_motor_sha = _git(motor, "rev-parse", "HEAD").stdout.strip()
    invalid.write_text(
        invalid.read_text(encoding="utf-8").replace(current_motor_sha, "0" * 40),
        encoding="utf-8",
    )
    assert _run_direct(monkeypatch, motor, dest, invalid) == 1
    assert "sha de corte invalido para motor" in capsys.readouterr().out


def test_m05_retro_cannot_change_fixed_cut(tmp_path, monkeypatch, capsys):
    motor, dest, motor_sha, dest_sha, nonce = _fixture(tmp_path)
    path = _log(dest, _emit(motor, dest, nonce))
    other_motor_sha = _commit(motor, "motor-x")
    _state(
        dest,
        "p13",
        {
            "head_at_retro": {"motor": other_motor_sha, "destino": dest_sha},
            "pending_k_failures": [],
        },
    )
    assert _run_direct(monkeypatch, motor, dest, path) == 1
    assert (
        "corte declarado distinto del ya fijado para motor" in capsys.readouterr().out
    )
    assert motor_sha != other_motor_sha


@pytest.mark.parametrize("entries, expected", [(5, 0), (6, 1)])
def test_m06_proposed_entries_have_maximum_five(
    tmp_path, monkeypatch, capsys, entries, expected
):
    motor, dest, _motor_sha, _dest_sha, nonce = _fixture(tmp_path)
    path = _log(dest, _emit(motor, dest, nonce, entries=entries))
    assert _run_direct(monkeypatch, motor, dest, path) == expected
    out = capsys.readouterr().out
    if expected:
        assert "6 entradas PROPUESTA (maximo 5)" in out

    if entries == 5:
        text = path.read_text(encoding="utf-8").replace(
            retro.NONCE_FMT.format(nonce=nonce),
            "- Estado: PROPUESTA\n" + retro.NONCE_FMT.format(nonce=nonce),
        )
        path.write_text(text, encoding="utf-8")
        assert _run_direct(monkeypatch, motor, dest, path) == 0


@pytest.mark.parametrize("state_line", ["- Decision:   ", "- Estado: ACEPTADA"])
def test_m07_every_entry_needs_nonempty_decision(
    tmp_path, monkeypatch, capsys, state_line
):
    motor, dest, _motor_sha, _dest_sha, nonce = _fixture(tmp_path)
    text = _emit(motor, dest, nonce)
    if state_line.startswith("- Decision"):
        text = text.replace("- Decision: <texto>", state_line)
    else:
        text = text.replace(retro.ESTADO_PROPUESTA_LINE, state_line).replace(
            "- Decision: <texto>", ""
        )
    path = _log(dest, text)
    assert _run_direct(monkeypatch, motor, dest, path) == 1
    assert "entrada sin Decision: E1 (<titulo>)" in capsys.readouterr().out


def test_m08_nonce_selects_its_per_nonce_entry_not_aggregate(
    tmp_path, monkeypatch, capsys
):
    motor, dest, motor_sha, _dest_sha, target = _fixture(
        tmp_path, target_backends=("BA10",)
    )
    other, _ = ed.emit_nonce(
        dest,
        commit_sha=motor_sha,
        loop_id="P13-OTHER",
        issuer_role="orchestrator",
        issuer_backend_key="BA01",
    )
    _round(dest, motor_sha, other, "BA11")
    _round(dest, motor_sha, other, "BA12")
    path = _log(dest, _emit(motor, dest, target))
    assert _run_direct(monkeypatch, motor, dest, path) == 1
    assert "FAIL: 1/2 lentes distintas" in capsys.readouterr().out


def test_m09_audit_is_called_with_documentation_type_and_no_extra_policy(
    tmp_path, monkeypatch, capsys
):
    motor, dest, _motor_sha, _dest_sha, nonce = _fixture(tmp_path)
    calls = []
    original = cle.audit

    def spy(project_root, **kwargs):
        calls.append(kwargs)
        return original(project_root, **kwargs)

    monkeypatch.setattr(cle, "audit", spy)
    path = _log(dest, _emit(motor, dest, nonce))
    assert _run_direct(monkeypatch, motor, dest, path) == 0
    assert calls and calls[0] == {
        "commit_shas": [calls[0]["commit_shas"][0]],
        "deliverable_type": "documentation",
        "incluir_retro": True,
    }
    assert "phase" not in calls[0] and "delivery_authority" not in calls[0]
    capsys.readouterr()


@pytest.mark.parametrize(
    ("pending", "citation", "expected"),
    [
        ([], "", "K-DELTA: sin pendientes"),
        ([{"id": "k-delta-1"}], "", "k-delta-1 sin cita"),
        ([{"id": "k-delta-1"}], "k-delta-1", "K-DELTA: 1 pendientes citados"),
        ([{"id": "k-delta-1"}], "Cierre k-delta-1", "k-delta-1 sin cita"),
    ],
)
def test_m10_k_delta_requires_entry_citation(
    tmp_path, monkeypatch, capsys, pending, citation, expected
):
    motor, dest, _motor_sha, _dest_sha, nonce = _fixture(tmp_path)
    text = _emit(motor, dest, nonce)
    if citation:
        if citation.startswith("Cierre"):
            text = text.replace(
                retro.NONCE_FMT.format(nonce=nonce),
                citation + "\n" + retro.NONCE_FMT.format(nonce=nonce),
            )
        else:
            text = text.replace("- Indicador: <texto>", f"- Indicador: {citation}")
    path = _log(dest, text)
    _state(
        dest,
        "p13",
        {
            "head_at_retro": {"motor": None, "destino": None},
            "pending_k_failures": pending,
        },
    )
    rc = _run_direct(monkeypatch, motor, dest, path)
    assert (rc == 0) == (not pending or citation == "k-delta-1")
    assert expected in capsys.readouterr().out


def test_m11_failed_k_never_emits_cut(tmp_path, monkeypatch, capsys):
    motor, dest, _motor_sha, _dest_sha, nonce = _fixture(tmp_path)
    path = _log(dest, _emit(motor, dest, nonce))
    _state(
        dest,
        "p13",
        {
            "head_at_retro": {"motor": None, "destino": None},
            "pending_k_failures": [{"id": "k-delta-1"}],
        },
    )
    assert _run_direct(monkeypatch, motor, dest, path) == 1
    out = capsys.readouterr().out
    assert "VERDICT: FAIL" in out and "HEAD_AT_RETRO" not in out and "K_CUT" not in out


@pytest.mark.parametrize(
    "kind",
    [
        "nonce ausente",
        "nonce duplicado",
        "nonce no emitido",
        "1/2 lentes distintas",
        "cierre ausente",
        "cierre duplicado",
        "evaluacion de lentes no disponible",
    ],
)
def test_m13_invalid_lens_round_is_fail_with_user_warning(
    tmp_path, monkeypatch, capsys, kind
):
    target_backends = ("BA10",) if kind == "1/2 lentes distintas" else ("BA10", "BA11")
    motor, dest, _motor_sha, _dest_sha, nonce = _fixture(
        tmp_path, target_backends=target_backends
    )
    text = _emit(motor, dest, nonce)
    if kind == "nonce ausente":
        text = (
            "\n".join(
                line for line in text.splitlines() if not line.startswith("- Nonce:")
            )
            + "\n"
        )
    elif kind == "nonce duplicado":
        text += retro.NONCE_FMT.format(nonce=nonce) + "\n"
    elif kind == "nonce no emitido":
        text = text.replace(nonce, "f" * 32)
    elif kind == "cierre ausente":
        text = (
            "\n".join(
                line for line in text.splitlines() if line != retro.CIERRE_HEADING
            )
            + "\n"
        )
    elif kind == "cierre duplicado":
        text += retro.CIERRE_HEADING + "\n"
    path = _log(dest, text)
    if kind == "evaluacion de lentes no disponible":
        monkeypatch.setattr(
            retro,
            "_load_loop_execution",
            lambda _root: (_ for _ in ()).throw(ImportError("missing")),
        )
    else:
        monkeypatch.setattr(retro, "_load_loop_execution", lambda _root: cle)
    assert _run_direct(monkeypatch, motor, dest, path, load_loop=False) == 1
    out = capsys.readouterr().out
    assert "VERDICT: FAIL" in out and "AVISO USUARIO:" in out
    assert "K_DEGRADADA" not in out and "K-DEGRADADA" not in out
    source = SCRIPT.read_text(encoding="utf-8")
    assert "K_DEGRADADA" not in source and "K-DEGRADADA" not in source
    assert kind in out


def test_m14_m15_scope_surfaces_are_untouched():
    source = SCRIPT.read_text(encoding="utf-8")
    assert "reserve_activation" not in source
    assert "eligible_coverage" not in source
    assert (
        subprocess.run(
            [
                "git",
                "diff",
                "--quiet",
                "--",
                "scripts/guard_wiring_policy.yaml",
                ".agent/config/agents.json",
            ],
            cwd=ROOT,
            check=False,
        ).returncode
        == 0
    )


def test_m17_cold_help_and_full_guard_are_cwd_independent(tmp_path):
    motor, dest, _motor_sha, _dest_sha, nonce = _fixture(tmp_path)
    path = _log(dest, _emit(motor, dest, nonce))
    outside = tmp_path / "outside"
    outside.mkdir()
    help_result = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "--help"],
        cwd=outside,
        text=True,
        capture_output=True,
        check=False,
    )
    assert help_result.returncode == 0 and "usage:" in help_result.stdout
    full = subprocess.run(
        [
            sys.executable,
            "-I",
            str(SCRIPT),
            "--project-root",
            str(dest),
            "--motor-root",
            str(motor),
            "--pipeline",
            "p13",
            "--bitacora",
            str(path),
        ],
        cwd=outside,
        text=True,
        capture_output=True,
        check=False,
    )
    assert full.returncode == 0, full.stdout + full.stderr
    assert "VERDICT: GREEN" in full.stdout


def test_m19_ast_has_one_normative_source_and_named_round_trip_references():
    source = SCRIPT.read_text(encoding="utf-8")
    tree = ast.parse(source)
    names = {
        target.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Name)
    }
    assert {
        "MARKER_LINE",
        "MARKER_PREFIX",
        "HEADER_FMT",
        "HEADER_RE",
        "CORTE_FMT",
        "CORTE_LINE_RE",
        "ESTADO_PROPUESTA_LINE",
        "DECISION_LINE_PREFIX",
        "CIERRE_HEADING",
        "NONCE_FMT",
        "NONCE_LINE_RE",
        "NONCE_VALUE_RE",
    } <= names
    emitted = ast.get_source_segment(
        source,
        next(
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef) and node.name == "_emit_template"
        ),
    )
    validated = ast.get_source_segment(
        source,
        next(
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef) and node.name == "_validate"
        ),
    )
    for name in (
        "HEADER_FMT",
        "CORTE_FMT",
        "NONCE_FMT",
        "CIERRE_HEADING",
        "MARKER_LINE",
        "DECISION_LINE_PREFIX",
    ):
        assert name in emitted
    for name in (
        "HEADER_RE",
        "CORTE_LINE_RE",
        "NONCE_LINE_RE",
        "CIERRE_HEADING",
        "MARKER_LINE",
        "MARKER_PREFIX",
        "DECISION_LINE_PREFIX",
    ):
        assert name in validated
    assert source.count("## RETRO POR PIPELINE") == 2
    assert source.count("FORMATO_RETRO_P13_V2") == 2
    assert source.count("- Corte:") == 2
    assert source.count("### Cierre de la retro") == 1
    assert source.count("- Nonce:") == 2
    assert source.count("- Estado: PROPUESTA") == 1
    assert source.count("- Decision:") == 1


@pytest.mark.parametrize(
    "bad", ["zero", "two", "state-json", "head-map", "pending-items", "utf8"]
)
def test_m20_environment_inputs_fail_closed(tmp_path, monkeypatch, capsys, bad):
    motor, dest, _motor_sha, _dest_sha, nonce = _fixture(tmp_path)
    text = _emit(motor, dest, nonce)
    use_explicit = True
    if bad == "zero":
        path = None
        use_explicit = False
    elif bad == "two":
        path = _log(dest, text, name="one")
        _log(dest, text, name="two")
        use_explicit = False
    elif bad == "utf8":
        path = dest / "bad.md"
        path.write_bytes(b"\xff\xfe")
    else:
        path = _log(dest, text)
        if bad == "state-json":
            state_path = _state(dest, "p13", {"broken": True})
            state_path.write_text("{broken", encoding="utf-8")
        elif bad == "head-map":
            _state(dest, "p13", {"head_at_retro": [], "pending_k_failures": []})
        else:
            _state(
                dest,
                "p13",
                {
                    "head_at_retro": {"motor": None, "destino": None},
                    "pending_k_failures": [{"x": 1}],
                },
            )
    rc = _run_direct(monkeypatch, motor, dest, path if use_explicit else None)
    assert rc == 1
    out = capsys.readouterr().out
    assert "VERDICT: GREEN" not in out
    if bad == "zero":
        assert "bitacora no resuelta (0 candidatas)" in out
    elif bad == "two":
        assert "bitacora no resuelta (2 candidatas)" in out
    elif bad == "utf8":
        assert "bitacora ilegible" in out
    else:
        assert "estado ilegible" in out


def test_d01_documentation_fallback_is_measurably_two_not_four(tmp_path):
    dest, sha = _repo(tmp_path / "destino", "d01")
    nonce, _ = ed.emit_nonce(
        dest,
        commit_sha=sha,
        loop_id="D01",
        issuer_role="orchestrator",
        issuer_backend_key="BA01",
    )
    _round(dest, sha, nonce, "BA10")
    _round(dest, sha, nonce, "BA11")
    doc = cle.audit(dest, commit_shas=[sha], deliverable_type="documentation")[0]
    fallback = cle.audit(dest, commit_shas=[sha])[0]
    by_doc = next(item for item in doc["per_nonce"] if item["nonce"] == nonce)
    by_fallback = next(item for item in fallback["per_nonce"] if item["nonce"] == nonce)
    assert (doc["min_aplicado"], by_doc["distinct"], by_doc["ok"]) == (2, 2, True)
    assert (fallback["min_aplicado"], by_fallback["distinct"], by_fallback["ok"]) == (
        4,
        2,
        False,
    )
    script = ROOT / "scripts" / "check_loop_execution.py"
    common = [
        sys.executable,
        str(script),
        "--project-root",
        str(dest),
        "--commit-sha",
        sha,
    ]
    assert (
        subprocess.run(
            [*common, "--deliverable-type", "documentation"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        ).returncode
        == 0
    )
    assert (
        subprocess.run(
            common, cwd=ROOT, capture_output=True, text=True, check=False
        ).returncode
        == 1
    )


def test_401b_t01_ronda_de_esta_retro_pasa(tmp_path, monkeypatch, capsys):
    """Before: two lenses use this retro ticket.
    During: validate the emitted section against both scorecard rounds.
    After: the guard passes and prints both cut markers.
    """

    motor, destino, motor_sha, destino_sha, nonce = _fixture(
        tmp_path, target_backends=()
    )
    _round(destino, motor_sha, nonce, "BA10")
    _round(destino, motor_sha, nonce, "BA11")
    path = _log(destino, _old_section() + _emit(motor, destino, nonce))

    assert _run_direct(monkeypatch, motor, destino, path) == 0
    out = capsys.readouterr().out.splitlines()
    assert f"HEAD_AT_RETRO motor={motor_sha} destino={destino_sha}" in out
    assert f"K_CUT motor={motor_sha} destino={destino_sha}" in out


def test_401b_t02_ronda_de_otro_ticket(tmp_path, monkeypatch, capsys):
    """Before: both lenses belong to another ticket.
    During: validate the retro nonce and compare the complete ticket name.
    After: fail with the foreign ticket and no cut markers.
    """

    motor, destino, motor_sha, _destino_sha, nonce = _fixture(
        tmp_path, target_backends=()
    )
    for backend in ("BA10", "BA11"):
        _round(destino, motor_sha, nonce, backend, ticket="WOT-2026-566")
    path = _log(destino, _old_section() + _emit(motor, destino, nonce))

    assert _run_direct(monkeypatch, motor, destino, path) == 1
    out = capsys.readouterr().out.splitlines()
    assert (
        f"FAIL: ronda de otra cosa: nonce {nonce[:12]} pedido para "
        "WOT-2026-566; se esperaba RETRO-P13-p13"
    ) in out
    assert _corte(out) == []


def test_401b_t03_ronda_de_otra_retro(tmp_path, monkeypatch, capsys):
    """Before: both lenses use a different retro pipeline ticket.
    During: validate the nonce against the current pipeline.
    After: fail with the other retro name and no cut markers.
    """

    motor, destino, motor_sha, _destino_sha, nonce = _fixture(
        tmp_path, target_backends=()
    )
    for backend in ("BA10", "BA11"):
        _round(destino, motor_sha, nonce, backend, ticket="RETRO-P13-p13b")
    path = _log(destino, _old_section() + _emit(motor, destino, nonce))

    assert _run_direct(monkeypatch, motor, destino, path) == 1
    out = capsys.readouterr().out.splitlines()
    assert (
        f"FAIL: ronda de otra cosa: nonce {nonce[:12]} pedido para "
        "RETRO-P13-p13b; se esperaba RETRO-P13-p13"
    ) in out
    assert _corte(out) == []


def test_401b_t04_ronda_con_codigo_de_coordinadora(tmp_path, monkeypatch, capsys):
    """Before: both lenses carry a coordinator ticket.
    During: validate the exact ticket instead of its ticket family.
    After: fail with the coordinator code and no cut markers.
    """

    motor, destino, motor_sha, _destino_sha, nonce = _fixture(
        tmp_path, target_backends=()
    )
    for backend in ("BA10", "BA11"):
        _round(destino, motor_sha, nonce, backend, ticket="CO-410")
    path = _log(destino, _old_section() + _emit(motor, destino, nonce))

    assert _run_direct(monkeypatch, motor, destino, path) == 1
    out = capsys.readouterr().out.splitlines()
    assert (
        f"FAIL: ronda de otra cosa: nonce {nonce[:12]} pedido para "
        "CO-410; se esperaba RETRO-P13-p13"
    ) in out
    assert _corte(out) == []


@pytest.mark.parametrize(
    "case",
    ["buena-primero", "ajena-primero"],
    ids=["buena-primero", "ajena-primero"],
)
def test_401b_t05_mezcla(case, tmp_path, monkeypatch, capsys):
    """Before: one lens is good and one lens is foreign.
    During: run the two possible scorecard orders.
    After: fail only with the foreign ticket and no cut markers.
    """

    motor, destino, motor_sha, _destino_sha, nonce = _fixture(
        tmp_path, target_backends=()
    )
    rows = [
        ("BA10", "RETRO-P13-p13"),
        ("BA11", "WOT-2026-566"),
    ]
    if case == "ajena-primero":
        rows.reverse()
    for backend, ticket in rows:
        _round(destino, motor_sha, nonce, backend, ticket=ticket)
    path = _log(destino, _old_section() + _emit(motor, destino, nonce))

    assert _run_direct(monkeypatch, motor, destino, path) == 1
    out = capsys.readouterr().out.splitlines()
    assert (
        f"FAIL: ronda de otra cosa: nonce {nonce[:12]} pedido para "
        "WOT-2026-566; se esperaba RETRO-P13-p13"
    ) in out
    assert _corte(out) == []


def test_401b_t05b_varios_ajenos_sin_repetir(tmp_path, monkeypatch, capsys):
    """Before: three lenses contain two repeated and one distinct foreign ticket.
    During: validate and deduplicate foreign tickets in first-seen order.
    After: fail with the two unique names and no cut markers.
    """

    motor, destino, motor_sha, _destino_sha, nonce = _fixture(
        tmp_path, target_backends=()
    )
    _round(destino, motor_sha, nonce, "BA10", ticket="WOT-2026-566")
    _round(destino, motor_sha, nonce, "BA11", ticket="WOT-2026-566")
    _round(destino, motor_sha, nonce, "BA12", ticket="CO-410")
    path = _log(destino, _old_section() + _emit(motor, destino, nonce))

    assert _run_direct(monkeypatch, motor, destino, path) == 1
    out = capsys.readouterr().out.splitlines()
    assert (
        f"FAIL: ronda de otra cosa: nonce {nonce[:12]} pedido para "
        "WOT-2026-566, CO-410; se esperaba RETRO-P13-p13"
    ) in out
    assert _corte(out) == []


def test_401b_t06_sin_ticket(tmp_path, monkeypatch, capsys):
    """Before: both scorecard rounds omit their ticket field.
    During: validate missing ticket values as foreign rounds.
    After: fail with the missing-ticket label and no cut markers.
    """

    motor, destino, motor_sha, _destino_sha, nonce = _fixture(
        tmp_path, target_backends=()
    )
    _round(destino, motor_sha, nonce, "BA10", ticket=None)
    _round(destino, motor_sha, nonce, "BA11", ticket=None)
    path = _log(destino, _old_section() + _emit(motor, destino, nonce))

    assert _run_direct(monkeypatch, motor, destino, path) == 1
    out = capsys.readouterr().out.splitlines()
    assert (
        f"FAIL: ronda de otra cosa: nonce {nonce[:12]} pedido para "
        "(sin ticket); se esperaba RETRO-P13-p13"
    ) in out
    assert _corte(out) == []


def test_401b_t07_esta_retro_con_una_lente(tmp_path, monkeypatch, capsys):
    """Before: this retro has one valid lens only.
    During: validate ticket ownership and the minimum lens count.
    After: retain the one-of-two failure without a foreign-round cause.
    """

    motor, destino, motor_sha, _destino_sha, nonce = _fixture(
        tmp_path, target_backends=()
    )
    _round(destino, motor_sha, nonce, "BA10")
    path = _log(destino, _old_section() + _emit(motor, destino, nonce))

    assert _run_direct(monkeypatch, motor, destino, path) == 1
    out = capsys.readouterr().out.splitlines()
    assert "FAIL: 1/2 lentes distintas" in out
    assert not any("ronda de otra cosa" in line for line in out)
    assert _corte(out) == []


def test_401b_t08_nonce_no_emitido(tmp_path, monkeypatch, capsys):
    """Before: scorecard rounds use a nonce that was never emitted.
    During: validate nonce emission before checking ticket ownership.
    After: retain the nonce-not-emitted failure without a foreign-round cause.
    """

    motor, destino, motor_sha, _destino_sha, _nonce = _fixture(
        tmp_path, target_backends=()
    )
    inventado = "0" * 32
    _round(destino, motor_sha, inventado, "BA10", ticket="WOT-2026-566")
    _round(destino, motor_sha, inventado, "BA11", ticket="WOT-2026-566")
    path = _log(destino, _old_section() + _emit(motor, destino, inventado))

    assert _run_direct(monkeypatch, motor, destino, path) == 1
    out = capsys.readouterr().out.splitlines()
    assert "FAIL: nonce no emitido" in out
    assert not any("ronda de otra cosa" in line for line in out)
    assert _corte(out) == []


@pytest.mark.parametrize(
    "ticket, rc_esperado",
    [("RETRO-P13-p13", 0), ("WOT-2026-566", 1)],
    ids=["bueno", "ajeno"],
)
def test_401b_t09_por_equivalencia(ticket, rc_esperado, tmp_path, monkeypatch, capsys):
    """Before: the nonce and rounds belong to the source commit.
    During: validate the retro through the equivalence path.
    After: accept the good ticket and reject the foreign one.
    """

    motor, destino, source, target = _eq_motor(tmp_path)
    nonce = _eq_emit(destino, source, "UNI-2")
    _round(destino, source, nonce, "BA10", loop_id="UNI-2", ticket=ticket)
    _round(destino, source, nonce, "BA11", loop_id="UNI-2", ticket=ticket)
    path = _log(destino, _old_section() + _emit(motor, destino, nonce))

    assert _run_direct(None, motor, destino, path, load_loop=False) == rc_esperado
    out = capsys.readouterr().out.splitlines()
    if ticket == "RETRO-P13-p13":
        assert "VERDICT: GREEN" in out
        assert f"EQUIVALENCIA {target} <- {source}: BA10" in out
    else:
        assert (
            f"FAIL: ronda de otra cosa: nonce {nonce[:12]} pedido para "
            "WOT-2026-566; se esperaba RETRO-P13-p13"
        ) in out
        assert _corte(out) == []


def test_401b_t10_aviso_al_usuario(tmp_path, monkeypatch, capsys):
    """Before: both lenses belong to another ticket.
    During: validate the round and construct the user warning.
    After: print the exact warning and keep the cut absent.
    """

    motor, destino, motor_sha, _destino_sha, nonce = _fixture(
        tmp_path, target_backends=()
    )
    for backend in ("BA10", "BA11"):
        _round(destino, motor_sha, nonce, backend, ticket="WOT-2026-566")
    path = _log(destino, _old_section() + _emit(motor, destino, nonce))

    assert _run_direct(monkeypatch, motor, destino, path) == 1
    out = capsys.readouterr().out.splitlines()
    assert (
        f"AVISO USUARIO: K sin ronda valida de lentes (ronda de otra cosa: "
        f"nonce {nonce[:12]} pedido para WOT-2026-566; se esperaba "
        "RETRO-P13-p13); K queda en FAIL, sin estado degradado."
    ) in out
    assert _corte(out) == []


def test_401b_t11_ida_y_vuelta(tmp_path, monkeypatch, capsys):
    """Before: no scorecard rounds exist when the template is emitted.
    During: extract its sole round ticket and record both lenses with it.
    After: the generated text validates as green.
    """

    motor, destino, motor_sha, _destino_sha, nonce = _fixture(
        tmp_path, target_backends=()
    )
    text = _emit(motor, destino, nonce)
    round_lines = [
        line for line in text.splitlines() if line.startswith("- Ronda: --ticket ")
    ]
    assert len(round_lines) == 1
    ticket = round_lines[0][len("- Ronda: --ticket ") :]
    _round(destino, motor_sha, nonce, "BA10", ticket=ticket)
    _round(destino, motor_sha, nonce, "BA11", ticket=ticket)
    path = _log(destino, _old_section() + text)

    assert _run_direct(monkeypatch, motor, destino, path) == 0
    out = capsys.readouterr().out.splitlines()
    assert "VERDICT: GREEN" in out


def test_401b_t12_plantilla_sin_pipeline(tmp_path):
    """Before: the template command omits its pipeline identifier.
    During: invoke the CLI in template mode with the required fields except it.
    After: return status two with no stdout and a pipeline error.
    """

    motor, destino, _motor_sha, _destino_sha, nonce = _fixture(
        tmp_path, target_backends=()
    )
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            str(SCRIPT),
            "--emit-template",
            "--project-root",
            str(destino),
            "--motor-root",
            str(motor),
            "--co",
            "CO-382",
            "--date",
            "2026-12-21",
            "--nonce",
            nonce,
        ],
        cwd=ROOT.parent,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 2
    assert result.stdout == ""
    assert "--pipeline" in result.stderr


def test_401b_ticket_no_ascii_sale_escapado(tmp_path, monkeypatch, capsys):
    """Before: both lenses carry a ticket with non-ASCII characters.
    During: validate and render the foreign ticket through the ASCII guard.
    After: fail with escaped output and ASCII-only captured lines.
    """

    motor, destino, motor_sha, _destino_sha, nonce = _fixture(
        tmp_path, target_backends=()
    )
    ticket = "CO-\u00e9\u2192"
    _round(destino, motor_sha, nonce, "BA10", ticket=ticket)
    _round(destino, motor_sha, nonce, "BA11", ticket=ticket)
    path = _log(destino, _old_section() + _emit(motor, destino, nonce))

    assert _run_direct(monkeypatch, motor, destino, path) == 1
    out = capsys.readouterr().out.splitlines()
    assert any(
        line.startswith("FAIL: ronda de otra cosa") and r"CO-\xe9\u2192" in line
        for line in out
    )
    assert all(line.isascii() for line in out)
    assert _corte(out) == []


def test_580e_c06_fase_k_pasa_con_retro_registrada_por_cli(tmp_path: Path) -> None:
    """Before: el fixture no aporta rondas y el nonce usa UNI-2.
    During: registra dos lentes con la CLI real y valida la bitacora por subprocess.
    After: las filas son retro y check_retro_p13 devuelve VERDICT GREEN.
    """
    from tests.unit.test_record_t3_lens import (
        _distinct_registered_lens_key,
        _record_command,
    )

    motor, destino, motor_sha, _destino_sha, _old_nonce = _fixture(
        tmp_path, target_backends=()
    )
    subprocess.run(
        ["git", "-C", str(destino), "fetch", "-q", str(motor), motor_sha],
        check=True,
    )
    nonce, _ = ed.emit_nonce(
        destino,
        commit_sha=motor_sha,
        loop_id="UNI-2",
        issuer_role="orchestrator",
        issuer_backend_key="BA01",
        nonce="580e0000000000000000000000000006",
    )
    second_key = _distinct_registered_lens_key(
        json.loads(
            (ROOT / ".agent" / "config" / "agents.json").read_text(encoding="utf-8")
        )
    )
    for index, backend in enumerate(("BA273", second_key), start=1):
        output = destino / f"c06-{index}.txt"
        output.write_text(
            f"Hallazgo sustantivo para {nonce}.\nVEREDICTO: APPROVE\n",
            encoding="utf-8",
        )
        result = subprocess.run(
            _record_command(
                destino,
                output,
                commit=motor_sha,
                ticket="RETRO-P13-p13",
                nonce=nonce,
                candidato=backend,
            ),
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0
    rows = [
        json.loads(line)
        for line in (destino / ".agent" / "runtime" / "ensemble" / "scorecard.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    assert [row["objeto"] for row in rows] == ["retro", "retro"]
    bitacora = _log(destino, _emit(motor, destino, nonce))
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--project-root",
            str(destino),
            "--motor-root",
            str(motor),
            "--pipeline",
            "p13",
            "--bitacora",
            str(bitacora),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0
    assert "VERDICT: GREEN" in result.stdout
