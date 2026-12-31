"""Mechanism tests for the disposable order rehearsal."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from scripts.flight import ensayar_orden as eo


ORIGINAL_CONTROLES = eo._controles


def _git(repo: Path, *args: str) -> None:
    """Run one toy-repository Git command with an explicit identity."""
    env = os.environ.copy()
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=fixture",
            "-c",
            "user.email=fixture@example.invalid",
            *args,
        ],
        cwd=repo,
        env=env,
        check=True,
        capture_output=True,
    )


def _commit(repo: Path, message: str = "fixture") -> None:
    """Commit all current toy-repository changes."""
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)


@pytest.fixture
def mundo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Create isolated motor and destination toy repositories."""
    global_file = tmp_path / "global.gitconfig"
    global_file.write_text("", encoding="utf-8", newline="\n")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_file))
    temporal = tmp_path / "tmp"
    temporal.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temporal))

    motor = tmp_path / "motor"
    destino = tmp_path / "destino"
    for repo in (motor, destino):
        repo.mkdir()
        _git(repo, "init", "-q", "-b", "main")
    (motor / "motor.txt").write_text("motor\n", encoding="utf-8", newline="\n")
    _commit(motor)

    (destino / ".gitignore").write_text(
        ".agent/config/motor_destination_link.json\n",
        encoding="utf-8",
        newline="\n",
    )
    (destino / "dato.txt").write_text("dato\n", encoding="utf-8", newline="\n")
    collaboration = destino / ".agent" / "collaboration"
    collaboration.mkdir(parents=True)
    for name in ("A", "B", "C"):
        (collaboration / f"FICHA_{name}.md").write_text(
            f"# FICHA_{name}\n", encoding="utf-8", newline="\n"
        )
    link = destino / ".agent" / "config" / "motor_destination_link.json"
    link.parent.mkdir(parents=True)
    link.write_text(
        json.dumps(
            {
                "motor_root": "old-motor",
                "motor_checkout": "old-checkout",
                "destination_root": "old-destination",
                "motor_workspace_root": "old-workspace",
                "ticket_prefix": "WOT",
            },
            indent=2,
        ),
        encoding="utf-8",
        newline="\n",
    )
    _commit(destino)
    link.write_bytes(b"\xef\xbb\xbf" + link.read_bytes())

    carpeta = tmp_path / "pasos"
    carpeta.mkdir()
    monkeypatch.setattr(eo, "MOTOR_ROOT", motor)
    monkeypatch.setattr(eo, "_controles", lambda *args: [])
    mundo = SimpleNamespace(
        root=tmp_path,
        motor=motor,
        destino=destino,
        carpeta=carpeta,
        temporal=temporal,
    )

    def corre(pasos: str, destino_override: Path | None = None) -> int:
        """Write and run one steps file through the public entry point."""
        script = carpeta / "pasos.sh"
        script.write_text(pasos, encoding="utf-8", newline="\n")
        target = destino if destino_override is None else destino_override
        return eo.main(["--project-root", str(target), "--pasos", str(script)])

    mundo.corre = corre
    return mundo


def test_075o_c01_temporal_dentro_de_git(mundo, monkeypatch, capsys) -> None:
    """Reject a temporary directory located inside a toy Git tree."""
    host = mundo.root / "host"
    host.mkdir()
    _git(host, "init", "-q", "-b", "main")
    nested = host / "nested"
    nested.mkdir()
    (nested / "old.txt").write_text("old\n", encoding="utf-8")
    monkeypatch.setattr(tempfile, "tempdir", str(nested))
    before = sorted(path.relative_to(nested).as_posix() for path in nested.rglob("*"))
    rc = mundo.corre('echo ran > "$ENSAYO_CARPETA/ran.txt"\n')
    salida = capsys.readouterr().out
    assert rc == 2, salida
    assert (
        sorted(path.relative_to(nested).as_posix() for path in nested.rglob("*"))
        == before
    )
    assert not (mundo.carpeta / "ran.txt").exists()


def test_075o_c02_clon_ajeno(mundo, monkeypatch, capsys) -> None:
    """Reject a clone implementation that creates a destination worktree."""
    config = (mundo.destino / ".git" / "config").read_bytes()

    def worktree(destino, clon, ganchos, env):
        """Create the deliberately foreign worktree used by this test."""
        subprocess.run(
            ["git", "-C", str(destino), "worktree", "add", "--detach", str(clon)],
            env=env,
            check=True,
            capture_output=True,
        )

    monkeypatch.setattr(eo, "_clonar", worktree)
    rc = mundo.corre('echo no > "$ENSAYO_CARPETA/ran.txt"\n')
    salida = capsys.readouterr().out
    assert rc == 2, salida
    assert (mundo.destino / ".git" / "config").read_bytes() == config
    assert not (mundo.carpeta / "ran.txt").exists()


def test_075o_c03_enlace_con_bom(mundo, capsys) -> None:
    """Rewrite the copied link without a BOM and with run-specific roots."""
    rc = mundo.corre(
        'cp "$ENSAYO_DESTINO/.agent/config/motor_destination_link.json" "$ENSAYO_CARPETA/link.json"\n'
        'printf "%s" "$ENSAYO_DESTINO" > "$ENSAYO_CARPETA/destino.txt"\n'
    )
    salida = capsys.readouterr().out
    assert rc == 0, salida
    raw = (mundo.carpeta / "link.json").read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    value = json.loads(raw.decode("utf-8"))
    assert value["motor_root"] == mundo.motor.as_posix()
    assert value["motor_checkout"] == mundo.motor.as_posix()
    destino_clon = (mundo.carpeta / "destino.txt").read_text()
    assert value["destination_root"] == value["motor_workspace_root"] == destino_clon
    assert value["ticket_prefix"] == "WOT"
    assert value["destination_root"] != mundo.destino.as_posix()


@pytest.mark.parametrize("caso", ["ausente", "ilegible", "no_objeto"])
def test_075o_c03_enlace_malo(mundo, caso: str, capsys) -> None:
    """Refuse missing, unreadable, and non-object links before steps run."""
    link = mundo.destino / ".agent" / "config" / "motor_destination_link.json"
    if caso == "ausente":
        link.unlink()
    elif caso == "ilegible":
        link.write_text("{", encoding="utf-8", newline="\n")
    else:
        link.write_text("[]", encoding="utf-8", newline="\n")
    rc = mundo.corre('echo ran > "$ENSAYO_CARPETA/ran.txt"\n')
    salida = capsys.readouterr().out
    assert rc == 2, salida
    assert not (mundo.carpeta / "ran.txt").exists()


def test_075o_c03_el_envio_no_llega(mundo, capsys) -> None:
    """Keep a step push away from the destination repository."""
    rc = mundo.corre(
        "echo nuevo > nuevo.txt\n"
        "git add nuevo.txt\n"
        "git commit -q -m ensayo\n"
        "! git push -q origin HEAD:refs/heads/nueva\n"
    )
    salida = capsys.readouterr().out
    assert rc == 0, salida
    result = subprocess.run(
        [
            "git",
            "-C",
            str(mundo.destino),
            "show-ref",
            "--verify",
            "--quiet",
            "refs/heads/nueva",
        ],
        check=False,
        capture_output=True,
    )
    assert result.returncode != 0


def test_075o_c04_ganchos_globales(mundo, capsys) -> None:
    """Prevent global destination hooks from running in the clone."""
    hooks = mundo.root / "global-hooks"
    hooks.mkdir()
    marks = mundo.root / "marks.txt"
    body = f"#!/bin/sh\necho x >> '{marks.as_posix()}'\n"
    for name in ("pre-commit", "post-checkout"):
        hook = hooks / name
        hook.write_text(body, encoding="utf-8", newline="\n")
        hook.chmod(0o700)
    Path(os.environ["GIT_CONFIG_GLOBAL"]).write_text(
        f"[core]\n\thooksPath = {hooks.as_posix()}\n",
        encoding="utf-8",
        newline="\n",
    )
    rc = mundo.corre(
        "echo nuevo > nuevo.txt\ngit add nuevo.txt\ngit commit -q -m ensayo\n"
    )
    salida = capsys.readouterr().out
    assert rc == 0, salida
    marcas = 0 if not marks.exists() else len(marks.read_text().splitlines())
    assert marcas == 0


def test_075o_c05_bash_clon_y_variables(mundo, monkeypatch, capsys) -> None:
    """Use Git's Windows Bash and expose the seven rehearsal variables."""
    if os.name == "nt":
        falso = mundo.root / "fake-path"
        falso.mkdir()
        shutil.copyfile(
            Path(os.environ["SYSTEMROOT"]) / "System32" / "whoami.exe",
            falso / "bash.exe",
        )
        monkeypatch.setenv("PATH", str(falso) + os.pathsep + os.environ["PATH"])
    pasos = (
        'git -C "" rev-parse --show-toplevel > "$ENSAYO_CARPETA/vars.txt"\n'
        'printf "%s\n" "$AGENT_PROJECT_ROOT" "$ENSAYO_DESTINO" "$ENSAYO_MOTOR" '
        '"$ENSAYO_CARPETA" "$ENSAYO_PYTHON" "$PYTHONUTF8" '
        '"$PYTHONDONTWRITEBYTECODE" >> "$ENSAYO_CARPETA/vars.txt"\n'
    )
    rc = mundo.corre(pasos)
    salida = capsys.readouterr().out
    assert rc == 0, salida
    values = (mundo.carpeta / "vars.txt").read_text().splitlines()
    assert values[0] == values[1] == values[2]
    assert Path(values[0]).is_relative_to(mundo.temporal)
    assert values[3] == mundo.motor.as_posix()
    assert values[4] == mundo.carpeta.as_posix()
    assert values[5] == Path(sys.executable).as_posix()
    assert values[6:] == ["1", "1"]
    assert all("\\" not in value for value in values)


@pytest.mark.parametrize("caso", ["fallo", "sin_definir", "negacion"])
def test_075o_c05_rc_de_los_pasos(mundo, caso: str, capsys) -> None:
    """Enforce Bash -e and -u while allowing final negation."""
    pasos = {
        "fallo": "false\ntrue\n",
        "sin_definir": 'echo "$NO_EXISTE_075O"\ntrue\n',
        "negacion": "! false\nif false; then exit 1; fi\n",
    }[caso]
    esperado = 0 if caso == "negacion" else 1
    rc = mundo.corre(pasos)
    salida = capsys.readouterr().out
    assert rc == esperado, salida


def test_075o_c06_variables_de_git(mundo, monkeypatch, capsys) -> None:
    """Drop inherited repository selectors before running the steps."""
    marks = mundo.root / "bad-hook.txt"
    hooks = mundo.root / "bad-hooks"
    hooks.mkdir()
    (hooks / "pre-commit").write_text(
        f"#!/bin/sh\necho bad >> '{marks.as_posix()}'\n",
        encoding="utf-8",
        newline="\n",
    )
    (hooks / "pre-commit").chmod(0o700)
    monkeypatch.setenv("GIT_DIR", str(mundo.destino / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(mundo.destino))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.hooksPath")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", str(hooks))
    config = (mundo.destino / ".git" / "config").read_bytes()
    head = subprocess.run(
        ["git", "-C", str(mundo.destino), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    rc = mundo.corre(
        "echo nuevo > nuevo.txt\ngit add nuevo.txt\ngit commit -q -m ensayo\n"
    )
    salida = capsys.readouterr().out
    monkeypatch.delenv("GIT_DIR")
    monkeypatch.delenv("GIT_WORK_TREE")
    monkeypatch.delenv("GIT_CONFIG_COUNT")
    monkeypatch.delenv("GIT_CONFIG_KEY_0")
    monkeypatch.delenv("GIT_CONFIG_VALUE_0")
    assert rc == 0, salida
    assert (mundo.destino / ".git" / "config").read_bytes() == config
    assert (
        subprocess.run(
            ["git", "-C", str(mundo.destino), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        == head
    )
    marcas = 0 if not marks.exists() else len(marks.read_text().splitlines())
    assert marcas == 0


def test_075o_c07_cada_control(mundo, monkeypatch, capsys) -> None:
    """Run and print the rc of every control, including a failed one."""
    commands = [
        (
            "uno",
            [
                sys.executable,
                "-c",
                "from pathlib import Path; import os; "
                "Path(os.environ['ENSAYO_CARPETA'], 'uno').write_text('uno'); "
                "raise SystemExit(1)",
            ],
        ),
        (
            "dos",
            [
                sys.executable,
                "-c",
                "from pathlib import Path; import os; "
                "Path(os.environ['ENSAYO_CARPETA'], 'dos').write_text('dos')",
            ],
        ),
    ]
    monkeypatch.setattr(eo, "_controles", lambda *args: commands)
    rc = mundo.corre(
        "echo limpio > limpio.txt\ngit add limpio.txt\ngit commit -q -m ensayo\n"
    )
    salida = capsys.readouterr().out
    assert rc == 1, salida
    assert (mundo.carpeta / "uno").exists()
    assert (mundo.carpeta / "dos").exists()
    assert "control uno rc=1" in salida
    assert "control dos rc=0" in salida


def test_075o_c08_lista_real(mundo) -> None:
    """Build the three required control scripts and ficha commands."""
    original = ORIGINAL_CONTROLES
    real_motor = Path(eo.__file__).parents[2]
    fichas = [
        ".agent/collaboration/FICHA_A.md",
        ".agent/collaboration/FICHA_C.md",
    ]
    orders = original(real_motor, mundo.destino, "base-sha", fichas)
    names = [Path(order[1]).name for _name, order in orders]
    assert names[:3] == [
        "check_backlog_contract.py",
        "check_backlog_admission.py",
        "check_backlog_dependency_graph.py",
    ]
    assert set(names) == {
        "check_backlog_contract.py",
        "check_backlog_admission.py",
        "check_backlog_dependency_graph.py",
    }
    assert all(Path(order[1]).exists() for _name, order in orders)
    ficha_orders = [order for _name, order in orders if "--check-ficha" in order]
    assert len(ficha_orders) == len(fichas)
    assert [order[order.index("--check-ficha") + 1] for order in ficha_orders] == fichas
    assert all("--for-admission" in order for order in ficha_orders)
    assert orders[0][1][2:] == ["--project-root", mundo.destino.as_posix()]
    assert orders[1][1][2:] == [
        "--git-root",
        mundo.destino.as_posix(),
        "--base",
        "base-sha",
        "--head",
        "HEAD",
    ]
    assert orders[2][1][2:] == ["--project-root", mundo.destino.as_posix()]


def test_075o_c08_fichas_del_tramo(mundo, monkeypatch, capsys) -> None:
    """Pass only changed top-level collaboration fichas to the controls."""
    recibidas = []

    def fake(*args):
        """Record the changed ficha list and disable external controls."""
        recibidas.append(args[3])
        return []

    monkeypatch.setattr(eo, "_controles", fake)
    pasos = (
        "printf 'changed\n' >> .agent/collaboration/FICHA_A.md\n"
        "printf 'd\n' > .agent/collaboration/FICHA_D.md\n"
        "rm .agent/collaboration/FICHA_C.md\n"
        "mkdir -p .agent/collaboration/_archive\n"
        "printf 'e\n' > .agent/collaboration/_archive/FICHA_E.md\n"
        "git add -A .agent/collaboration\n"
        "git commit -q -m ensayo\n"
    )
    rc = mundo.corre(pasos)
    salida = capsys.readouterr().out
    assert rc == 0, salida
    assert recibidas == [
        [
            ".agent/collaboration/FICHA_A.md",
            ".agent/collaboration/FICHA_D.md",
        ]
    ]


@pytest.mark.parametrize("caso", ["mixto", "resto", "limpio", "mixto_con_atributos"])
def test_075o_c09_finales_y_restos(mundo, caso: str, capsys) -> None:
    """Reject mixed endings and residue while accepting a clean commit."""
    pasos = {
        "mixto": "printf 'a\\r\\nb\\n' > mixto.txt\n"
        "git add mixto.txt\n"
        "git commit -q -m ensayo\n",
        "resto": "printf 'resto\n' > resto.txt\n",
        "limpio": "printf 'lf\n' > limpio.txt\n"
        "git add limpio.txt\n"
        "git commit -q -m ensayo\n",
        "mixto_con_atributos": "printf '*.txt text eol=crlf\n' > .gitattributes\n"
        "printf 'a\\r\\nb\\n' > mixto.txt\n"
        "git add .gitattributes mixto.txt\n"
        "git commit -q -m ensayo\n",
    }[caso]
    rc = mundo.corre(pasos)
    salida = capsys.readouterr().out
    assert rc == (0 if caso == "limpio" else 1), salida
    if caso in ("mixto", "mixto_con_atributos"):
        assert "mixto.txt" in salida
    if caso == "resto":
        assert "resto.txt" in salida


@pytest.mark.parametrize("caso", ["destino", "motor"])
def test_075o_c10_config_cambiada(mundo, caso: str, capsys) -> None:
    """Report a direct configuration write in either watched repository."""
    target = mundo.destino if caso == "destino" else mundo.motor
    config = target / ".git" / "config"
    pasos = f"printf '# cambio\\n' >> '{config.as_posix()}'\n"
    rc = mundo.corre(pasos)
    salida = capsys.readouterr().out
    assert rc == 1, salida
    assert str(config) in salida


@pytest.mark.parametrize("caso", ["avanza", "quieto"])
def test_075o_c10_head_solo_avisa(mundo, caso: str, capsys) -> None:
    """Warn when the real toy destination HEAD advances outside the clone."""
    if caso == "avanza":
        pasos = (
            f"git -C '{mundo.destino.as_posix()}' -c user.name=fuera "
            "-c user.email=fuera@example.invalid commit -q --allow-empty -m fuera\n"
        )
    else:
        pasos = "true\n"
    rc = mundo.corre(pasos)
    salida = capsys.readouterr().out
    assert rc == 0, salida
    assert ("AVISO" in salida) == (caso == "avanza")


@pytest.mark.parametrize("caso", ["acierto", "paso", "control"])
def test_075o_c11_carpeta_borrada(mundo, monkeypatch, caso: str, capsys) -> None:
    """Remove the private tree after success, step failure, or control failure."""
    if caso == "control":
        monkeypatch.setattr(
            eo,
            "_controles",
            lambda *args: [("control", [sys.executable, "-c", "raise SystemExit(1)"])],
        )
    pasos = "echo nuevo > nuevo.txt\ngit add nuevo.txt\ngit commit -q -m ensayo\n"
    if caso == "paso":
        pasos += "false\n"
    esperado = 0 if caso == "acierto" else 1
    rc = mundo.corre(pasos)
    salida = capsys.readouterr().out
    assert rc == esperado, salida
    assert list(mundo.temporal.iterdir()) == []


def test_075o_c11_borrado_que_falla(mundo, monkeypatch, capsys) -> None:
    """Turn cleanup failure into rc 1 and report the retained path."""
    guardada = []

    def no_borra(path):
        """Keep the private tree to exercise the cleanup failure branch."""
        guardada.append(path)
        return False

    monkeypatch.setattr(eo, "_borrar", no_borra)
    rc = mundo.corre(
        "echo limpio > limpio.txt\ngit add limpio.txt\ngit commit -q -m ensayo\n"
    )
    salida = capsys.readouterr().out
    assert rc == 1, salida
    assert guardada and guardada[0].as_posix() in salida
    assert guardada[0].exists()


@pytest.mark.parametrize("caso", ["pasos_ausentes", "destino_no_repo"])
def test_075o_c12_no_se_monta(mundo, caso: str, capsys) -> None:
    """Return rc 2 without running steps when mounting cannot start."""
    script = mundo.carpeta / "pasos.sh"
    script.write_text(
        'echo ran > "$ENSAYO_CARPETA/ran.txt"\n',
        encoding="utf-8",
        newline="\n",
    )
    if caso == "pasos_ausentes":
        script.unlink()
        rc = eo.main(["--project-root", str(mundo.destino), "--pasos", str(script)])
    else:
        bad = mundo.root / "no-repo"
        (bad / ".agent" / "config").mkdir(parents=True)
        (bad / ".agent" / "config" / "motor_destination_link.json").write_text(
            "{}", encoding="utf-8", newline="\n"
        )
        rc = eo.main(["--project-root", str(bad), "--pasos", str(script)])
    salida = capsys.readouterr().out
    assert rc == 2, salida
    assert list(mundo.temporal.iterdir()) == []
    assert not (mundo.carpeta / "ran.txt").exists()


def test_075o_c13_prompt() -> None:
    """Keep the existing line 88 and append the literal rehearsal section."""
    prompt = Path(eo.__file__).parents[2] / "prompts" / "backlog_admit.md"
    lines = prompt.read_text(encoding="utf-8").splitlines()
    assert (
        lines[87]
        == "  todo el historial de ampliaciones acumuladas sobre la fila padre para"
    )
    literal = "python scripts/flight/ensayar_orden.py --project-root <destino> --pasos <fichero.sh>"
    assert sum(literal in line for line in lines) == 1
    assert (
        lines[-1]
        == "- No es una jaula: un paso con la ruta real del destino o del motor escribe alli."
    )


def test_075o_c14_como_fichero(mundo, capsys) -> None:
    """Run the module as a file and reject a missing steps file with rc 2."""
    pasos = mundo.carpeta / "no-existe.sh"
    result = subprocess.run(
        [
            sys.executable,
            eo.__file__,
            "--project-root",
            str(mundo.destino),
            "--pasos",
            str(pasos),
        ],
        cwd=mundo.root,
        check=False,
        capture_output=True,
        text=True,
    )
    salida = result.stdout
    assert result.returncode == 2, salida
    assert "no se pudo montar" in salida
