"""WOT-2026-057c: la memoria del destino se lee del destino vivo.

La pareja de estos ensayos es un arbol de trabajo de git de verdad para git
(puntero, registro y puntero de vuelta), escrito a mano con el mismo formato que
deja git: el puntero del arbol lleva `gitdir: ` y el de vuelta, la ruta pelada.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


_MOTOR = Path(__file__).resolve().parents[2]
if str(_MOTOR) not in sys.path:
    sys.path.insert(0, str(_MOTOR))

import bus.memory_loader as loader  # noqa: E402
import scripts.memory_context as mc  # noqa: E402
from bus.memory_retirement import load_reference_universe  # noqa: E402
from bus.memory_root import MemoryRead, resolve_memory_read  # noqa: E402
from bus.paired_destination import resolve_paired_destination  # noqa: E402
from runtime.project_root import clear_cache  # noqa: E402
from scripts import check_memory_health as health  # noqa: E402
from scripts.prefix_resolver import _git_env_without_repo_identity  # noqa: E402


_ARCHIVE = Path(".agent") / "runtime" / "memory" / "archive"
_LOG = Path(".agent") / "runtime" / "memory" / "recall_log.jsonl"


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "-c",
            "user.name=prueba",
            "-c",
            "user.email=prueba@example.invalid",
            "-c",
            "core.autocrlf=false",
            "-c",
            "core.hooksPath=",
            *args,
        ],
        env=_git_env_without_repo_identity(),
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    ).stdout.strip()


def _lesson(root: Path, name: str, month: str) -> None:
    archive = root / _ARCHIVE
    archive.mkdir(parents=True, exist_ok=True)
    entry = {
        "id": f"obs-{name}",
        "timestamp": f"{month}-05T00:00:00+00:00",
        "topic": name,
        "signal": f"REGLA: leccion {name}",
        "source": "prueba",
        "source_ticket": "WOT-2026-057c",
    }
    with (archive / f"observations.{month}.jsonl").open(
        "a", encoding="utf-8", newline="\n"
    ) as handle:
        handle.write(json.dumps(entry) + "\n")


def _link(root: Path, motor: Path) -> None:
    config = root / ".agent" / "config"
    config.mkdir(parents=True, exist_ok=True)
    (config / "motor_destination_link.json").write_text(
        json.dumps({"motor_root": str(motor), "destination_root": str(root)}),
        encoding="utf-8",
    )


@pytest.fixture()
def topology(tmp_path, monkeypatch):
    """Motor, otro motor mas viejo, destino vivo y pareja parada en octubre."""
    monkeypatch.delenv("AGENT_PROJECT_ROOT", raising=False)
    clear_cache()
    motor = tmp_path / "trees" / "motor" / "vuelo"
    old_motor = tmp_path / "motor_viejo"
    live = tmp_path / "destino"
    pair = tmp_path / "trees" / "motor_workspace" / "vuelo"
    for root in (motor, old_motor, live, pair):
        (root / ".agent").mkdir(parents=True)
    (motor / ".claude").mkdir()
    _lesson(motor, "del-motor", "2026-10")
    _lesson(old_motor, "del-motor-viejo", "2026-10")
    _link(live, old_motor)
    _lesson(live, "de-octubre", "2026-10")

    _git(live, "init", "-q", "-b", "main")
    _git(live, "add", "-A", "-f")
    _git(live, "commit", "-q", "-m", "octubre")
    october = _git(live, "rev-parse", "HEAD")
    registry = live / ".git" / "worktrees" / "vuelo"
    registry.mkdir(parents=True)
    (registry / "gitdir").write_text(f"{(pair / '.git').as_posix()}\n", "utf-8")
    (registry / "commondir").write_text("../..\n", "utf-8")
    (registry / "HEAD").write_text(f"{october}\n", "utf-8")
    (pair / ".git").write_text(f"gitdir: {registry.as_posix()}\n", "utf-8")
    _git(pair, "reset", "-q", "--hard")
    _link(pair, motor)

    _lesson(live, "de-diciembre", "2026-12")
    _git(live, "add", "-A", "-f")
    _git(live, "commit", "-q", "-m", "diciembre")

    monkeypatch.setattr(mc, "_MOTOR_ROOT", motor)
    monkeypatch.chdir(motor)
    yield {"motor": motor, "old_motor": old_motor, "live": live, "pair": pair}
    clear_cache()


def _cli(monkeypatch, *args: str) -> tuple[int, str, str]:
    clear_cache()
    out, err = io.StringIO(), io.StringIO()
    monkeypatch.setattr(sys, "argv", ["memory_context.py", *args])
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = mc.main()
    clear_cache()
    return rc, out.getvalue(), err.getvalue()


def _hook():
    spec = importlib.util.spec_from_file_location(
        "ssh_057c", _MOTOR / ".agent" / "hooks" / "session_start_hook.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _index(hook, root: Path) -> str:
    clear_cache()
    text = hook._load_context(root, "startup", 4000)
    clear_cache()
    assert text is not None
    return text


def test_reads_the_live_destination_by_id(topology, monkeypatch) -> None:
    rc, out, _ = _cli(monkeypatch, "--recall", "--id", "obs-de-diciembre")
    assert rc == 0
    assert "leccion de-diciembre" in out


def test_motor_is_the_running_one_not_the_one_the_live_link_names(
    topology, monkeypatch
) -> None:
    assert _cli(monkeypatch, "--recall", "--id", "obs-del-motor")[0] == 0
    assert _cli(monkeypatch, "--recall", "--id", "obs-del-motor-viejo")[0] == 1


def test_hook_reads_the_live_destination_from_motor_and_from_pair(topology) -> None:
    hook = _hook()
    for root in (topology["motor"], topology["pair"]):
        text = _index(hook, root)
        assert "obs-de-diciembre" in text
        assert "destino=2" in text
        assert "motor=1" in text
    assert loader.current_memory_read() is None


def test_an_explicit_root_still_rules(topology, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_PROJECT_ROOT", str(topology["pair"]))
    rc, _, err = _cli(monkeypatch, "--recall", "--id", "obs-de-diciembre")
    assert rc == 1
    assert topology["pair"].as_posix() in err
    assert topology["live"].as_posix() + " " not in err
    assert os.environ["AGENT_PROJECT_ROOT"] == str(topology["pair"])


def test_each_root_reads_its_own_witness(topology, monkeypatch, tmp_path) -> None:
    """Testigos distintos en M, D y otro destino: cada raiz lee los suyos."""
    other = tmp_path / "otro_destino"
    _link(other, topology["old_motor"])
    _lesson(other, "de-otro-destino", "2026-12")
    witnesses = {"de-diciembre", "de-otro-destino", "del-motor", "del-motor-viejo"}
    expected = {
        None: {"de-diciembre", "del-motor"},
        topology["motor"]: {"del-motor"},
        topology["live"]: {"de-diciembre", "del-motor-viejo"},
        topology["pair"]: {"del-motor"},
        other: {"de-otro-destino", "del-motor-viejo"},
    }
    for root, seen in expected.items():
        if root is None:
            monkeypatch.delenv("AGENT_PROJECT_ROOT", raising=False)
        else:
            monkeypatch.setenv("AGENT_PROJECT_ROOT", str(root))
        found = {
            name
            for name in witnesses
            if _cli(monkeypatch, "--recall", "--id", f"obs-{name}")[0] == 0
        }
        assert found == seen, root


def test_only_the_two_readers_redirect() -> None:
    """Quien escribe o autoriza no puede leer otra raiz sin que esto lo diga."""
    users = {
        path.relative_to(_MOTOR).as_posix()
        for folder in ("bus", "runtime", "scripts", ".agent/hooks")
        for path in (_MOTOR / folder).rglob("*.py")
        if any(
            marker in path.read_text("utf-8", errors="replace")
            for marker in ("resolve_memory_read(", "reading_memory(")
        )
    }
    assert users == {
        "bus/memory_root.py",
        "bus/memory_loader.py",
        "scripts/memory_context.py",
        ".agent/hooks/session_start_hook.py",
    }


def test_every_other_use_of_the_pair_is_unchanged(topology) -> None:
    assert resolve_paired_destination(topology["motor"]) == topology["pair"]
    ids = {entry.get("id") for entry in load_reference_universe(topology["motor"])}
    assert ids == {"obs-del-motor", "obs-de-octubre"}


def test_configured_root_keeps_work_plan_and_status(topology, monkeypatch) -> None:
    _, out, _ = _cli(monkeypatch, "--status")
    assert f"Project root: {topology['pair']}" in out
    assert f"Memory root: {topology['live']}" in out


def test_recall_log_goes_with_the_memory_and_never_to_the_pair(
    topology, monkeypatch
) -> None:
    _cli(monkeypatch, "--recall", "--id", "obs-de-octubre")
    _cli(monkeypatch, "--recall", "--id", "obs-no-existe")
    assert not (topology["pair"] / _LOG).exists()
    lines = (topology["live"] / _LOG).read_text("utf-8").splitlines()
    assert len(lines) == 2
    _, out, _ = _cli(monkeypatch, "--usage-report", "--since", "2026-01-01")
    assert json.loads(out)["llamadas_reales"] == 2


def test_not_found_names_every_root_and_its_commit(topology, monkeypatch) -> None:
    head = _git(topology["live"], "rev-parse", "--short=12", "HEAD")
    for args in (
        ("--recall", "--id", "obs-no-existe"),
        ("--recall", "--query", "palabrainexistente"),
        ("--why", "obs-no-existe"),
    ):
        rc, _, err = _cli(monkeypatch, *args)
        assert rc == 1
        assert f"- {topology['live'].as_posix()} (commit {head})" in err
        assert f"- {topology['motor'].as_posix()} (commit no medido)" in err


def _break_pointer(t) -> None:
    (t["pair"] / ".git").write_text("esto no es un puntero\n", "utf-8")


def _break_bytes(t) -> None:
    (t["pair"] / ".git").write_bytes(b"gitdir: \xff\xfe\n")


def _break_back_pointer(t) -> None:
    registry = t["live"] / ".git" / "worktrees" / "vuelo"
    (registry / "gitdir").write_text("C:/otro/arbol/.git\n", "utf-8")


def _remove_registry(t) -> None:
    (t["pair"] / ".git").write_text(
        f"gitdir: {(t['live'] / 'no' / 'worktrees' / 'x').as_posix()}\n", "utf-8"
    )


def _remove_live_memory(t) -> None:
    (t["live"] / _ARCHIVE).rename(t["live"] / "apartado")


def _empty_live_memory(t) -> None:
    for path in (t["live"] / _ARCHIVE).iterdir():
        path.unlink()


@pytest.mark.parametrize(
    "damage",
    [
        _break_pointer,
        _break_bytes,
        _break_back_pointer,
        _remove_registry,
        _remove_live_memory,
        _empty_live_memory,
    ],
)
def test_a_broken_pair_falls_back_with_a_notice(topology, monkeypatch, damage) -> None:
    damage(topology)
    read = resolve_memory_read(topology["pair"], topology["motor"])
    assert read.read == topology["pair"]
    assert "puede ir atrasada" in read.notice
    rc, _, err = _cli(monkeypatch, "--recall", "--id", "obs-de-octubre")
    assert rc == 0
    assert err.startswith("[WARN] la memoria del destino se lee de la pareja")


def test_a_pair_that_is_not_a_git_tree_is_read_in_silence(topology) -> None:
    (topology["pair"] / ".git").unlink()
    expected = MemoryRead(topology["pair"], topology["pair"])
    assert resolve_memory_read(topology["pair"], topology["motor"]) == expected


def test_a_tree_that_is_not_the_pair_is_never_redirected(topology) -> None:
    other = topology["old_motor"]
    assert resolve_memory_read(topology["pair"], other).read == topology["pair"]
    assert resolve_memory_read(other, topology["motor"]).read == other


def test_reading_memory_restores_on_error(topology) -> None:
    read = MemoryRead(topology["pair"], topology["live"])
    with (
        pytest.raises(RuntimeError, match="a proposito"),
        loader.reading_memory(read),
    ):
        assert loader._get_repo_root() == topology["live"]
        raise RuntimeError("a proposito")
    assert loader.current_memory_read() is None


def test_lag_of_a_destination_tree_is_measured_against_its_principal(topology) -> None:
    lag = health._measure_lag(topology["pair"], is_motor=False)
    assert lag == {"ref": "main-worktree/HEAD", "lines": 1}
    assert health._measure_lag(topology["live"], is_motor=False) is None


def test_lag_of_a_stopped_motor_uses_the_known_origin(topology) -> None:
    root = topology["live"]
    _git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
    assert health._measure_lag(root, is_motor=True) is None
    _git(root, "reset", "-q", "--hard", "HEAD~1")
    lag = {"ref": "origin/main", "lines": 1}
    assert health._measure_lag(root, is_motor=True) == lag
    _git(root, "reset", "-q", "--hard", "origin/main")
    _lesson(root, "sin-publicar", "2027-01")
    october = root / _ARCHIVE / "observations.2026-10.jsonl"
    october.write_text(october.read_text("utf-8").replace("REGLA", "NORMA"), "utf-8")
    _git(root, "add", "-A", "-f")
    _git(root, "commit", "-q", "-m", "por delante")
    assert health._measure_lag(root, is_motor=True) is None


def test_lag_ignores_commits_that_do_not_touch_lessons(topology) -> None:
    root = topology["live"]
    (root / "otro.txt").write_text("x\n", "utf-8")
    _git(root, "add", "otro.txt")
    _git(root, "commit", "-q", "-m", "otro")
    _git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
    _git(root, "reset", "-q", "--hard", "HEAD~1")
    assert health._measure_lag(root, is_motor=True) is None


def test_lag_never_uses_the_network_and_never_raises(topology, monkeypatch) -> None:
    calls: list[list[str]] = []

    def _check_and_fail(cmd, **kwargs):
        calls.append(cmd)
        assert kwargs["timeout"] <= 2
        assert not {"fetch", "pull", "ls-remote"} & set(cmd)
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    monkeypatch.setattr(health.subprocess, "run", _check_and_fail)
    assert health._measure_lag(topology["pair"], is_motor=False) is None
    assert len(calls) == 1

    calls.clear()

    def _rev_list_then_fail(cmd, **kwargs):
        calls.append(cmd)
        assert kwargs["timeout"] <= 2
        assert not {"fetch", "pull", "ls-remote"} & set(cmd)
        if "rev-list" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="1\n")
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    monkeypatch.setattr(health.subprocess, "run", _rev_list_then_fail)
    assert health._measure_lag(topology["pair"], is_motor=False) is None
    assert len(calls) == 2
    assert "rev-list" in calls[0]
    assert "diff" in calls[1]


def test_health_line_puts_the_lag_first_and_keeps_its_cap(
    topology, monkeypatch
) -> None:
    hook = _hook()
    monkeypatch.setattr(hook, "_motor_root", lambda root: _MOTOR)
    monkeypatch.setattr(hook, "_dogfooding_workspace", lambda root: None)
    line = hook._health_line(topology["pair"])
    # El motor es el de verdad y tambien puede ir atrasado: su aviso iria antes.
    assert line.startswith("Salud de la memoria: ATRASADA la memoria del ")
    late = (
        "ATRASADA la memoria del destino: 1 lineas de lecciones distintas de "
        "main-worktree/HEAD; "
    )
    assert 0 < line.find(late) < line.index(": L1 ")
    assert len(line) <= hook._HEALTH_CAP
