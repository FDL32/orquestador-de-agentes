"""Tests for scripts/check_commit_worktree.py (WOT-2026-024s).

Every branch that returns 0 needs a mutation that can REACH it (lesson 021u): an
exemption that is dead code passes just as green as one that works. And every
branch that returns 0 is also a way for the guard to LIE, which is what the last
three tests here are about -- they were added after an adversarial audit found
the guard turning "I don't know" into "go ahead":

- `_git_current_branch()` returns None for a detached HEAD *and* for a missing
  git. `_find_dev_worktree()` returns None when no _dev exists *and* when the
  worktree query fails. With git broken, both fired, and the guard waved through
  the exact commit it exists to stop.
- `_dev` itself can be detached (conflicted rebase, bisect). The guard blocked
  that commit and told the user to go commit in _dev -- where they already were.

These tests are hermetic: they drive check() with a synthetic root and a fake
environment, monkeypatching the git helpers. They never consult the real
worktree, so their verdict is decided by the code under test and not by the
state of the developer's disk (the failure mode that WOT-2026-020q taught us).
"""

from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path

import pytest
from scripts.prefix_resolver import _git_env_without_repo_identity


_SPEC = importlib.util.spec_from_file_location(
    "check_commit_worktree",
    Path(__file__).resolve().parents[2] / "scripts" / "check_commit_worktree.py",
)
ccw = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(ccw)


def _motor(tmp_path: Path) -> Path:
    """A directory that looks like the motor (carries MANIFEST.distribute)."""
    (tmp_path / "MANIFEST.distribute").write_text("AGENTS.md\n", encoding="utf-8")
    return tmp_path


def _fake_git(
    monkeypatch,
    *,
    branch: str | None,
    dev: Path | None,
    worktrees: list[Path] | None = None,
) -> None:
    """Fake the three git helpers.

    `worktrees` defaults to a non-empty list: a working `git worktree list` ALWAYS
    names at least the current worktree, so the empty list is not a neutral default
    -- it is the signal that the query failed. Tests that want that must ask for it.
    """
    monkeypatch.setattr(ccw, "_git_current_branch", lambda _root: branch)
    monkeypatch.setattr(ccw, "_find_dev_worktree", lambda _root: dev)
    monkeypatch.setattr(
        ccw,
        "_git_worktree_list",
        lambda root: [root] if worktrees is None else worktrees,
    )


def test_blocks_commit_from_detached_motor_with_dev_worktree(tmp_path, monkeypatch):
    """The incident of 2026-07-14: motor + detached + a _dev worktree exists.

    Mutation: drop the detached check (treat every checkout as on-a-branch) ->
    this test fails. It is the only branch that returns non-zero.
    """
    root = _motor(tmp_path)
    _fake_git(monkeypatch, branch=None, dev=tmp_path / "motor_dev")

    code, msg = ccw.check(root, env={})

    assert code == 1
    assert "DETACHED" in msg
    assert "_dev" in msg


def test_allows_commit_when_on_a_branch(tmp_path, monkeypatch):
    """_dev itself: motor, but HEAD is on `main`. Commits land somewhere.

    Mutation: make the guard ignore the branch and block on the motor alone ->
    this test fails (and every commit in _dev would be blocked).
    """
    root = _motor(tmp_path)
    _fake_git(monkeypatch, branch="main", dev=tmp_path / "motor_dev")

    assert ccw.check(root, env={})[0] == 0


def test_allows_commit_in_a_repo_that_is_not_the_motor(tmp_path, monkeypatch):
    """A destination repo: detached or not, this guard is none of its business.

    Mutation: drop the MANIFEST.distribute check -> this test fails, and the
    guard would start blocking commits in every destination repo.
    """
    root = tmp_path  # no MANIFEST.distribute
    _fake_git(monkeypatch, branch=None, dev=tmp_path / "motor_dev")

    assert ccw.check(root, env={})[0] == 0


def test_allows_detached_commit_when_there_is_no_dev_worktree(tmp_path, monkeypatch):
    """A single-checkout motor: there is nowhere else to commit, so allow it.

    Mutation: drop the _dev lookup -> this test fails, and a perfectly valid
    single-worktree clone could no longer commit at all.
    """
    root = _motor(tmp_path)
    _fake_git(monkeypatch, branch=None, dev=None)

    assert ccw.check(root, env={})[0] == 0


def test_escape_hatch_allows_but_warns_loudly(tmp_path, monkeypatch):
    """A declared exception passes -- and says so. A silent override becomes a habit.

    Mutation: make the escape hatch return silently -> this test fails on the
    message assertion.
    """
    root = _motor(tmp_path)
    _fake_git(monkeypatch, branch=None, dev=tmp_path / "motor_dev")

    code, msg = ccw.check(root, env={ccw.ESCAPE_ENV: "1"})

    assert code == 0
    assert "WARNING" in msg
    assert ccw.ESCAPE_ENV in msg


def test_escape_hatch_only_honours_the_exact_value(tmp_path, monkeypatch):
    """A truthy-looking value is not an override: only "1" is.

    Guards against the classic `if env.get(X):` which any non-empty string opens.
    """
    root = _motor(tmp_path)
    _fake_git(monkeypatch, branch=None, dev=tmp_path / "motor_dev")

    assert ccw.check(root, env={ccw.ESCAPE_ENV: "false"})[0] == 1
    assert ccw.check(root, env={ccw.ESCAPE_ENV: "0"})[0] == 1
    assert ccw.check(root, env={ccw.ESCAPE_ENV: ""})[0] == 1


def test_an_unreadable_worktree_list_fails_closed(tmp_path, monkeypatch):
    """FAIL-OPEN, closed (found by an adversarial audit of this very guard).

    A working `git worktree list` always names at least the current worktree, so an
    empty list can ONLY mean the query failed -- git missing, not a repo, non-zero
    exit. The old code fed that into `_find_dev_worktree() is None -> return 0` and
    waved the commit through: two "I don't know"s cancelling into "go ahead".

    That is not a theoretical hole. With git off the PATH, `_git_current_branch()`
    ALSO returns None, so the guard saw "detached, no _dev" and allowed exactly the
    commit it exists to stop.

    Mutation: go back to trusting `_find_dev_worktree() is None` -> this test fails.
    """
    root = _motor(tmp_path)
    _fake_git(monkeypatch, branch=None, dev=None, worktrees=[])

    code, msg = ccw.check(root, env={})

    assert code == 2, "no poder determinar la topologia no es permiso para commitear"
    assert "cannot enumerate" in msg


def test_the_escape_hatch_still_works_when_the_topology_is_unreadable(
    tmp_path, monkeypatch
):
    """...but a DECLARED exception must survive the fail-closed, or the rescue path is
    dead exactly when it is needed (a rescue often happens on a broken checkout).

    The falso-rojo twin of the test above. Mutation: fail closed unconditionally,
    ignoring the escape hatch -> this test fails.
    """
    root = _motor(tmp_path)
    _fake_git(monkeypatch, branch=None, dev=None, worktrees=[])

    assert ccw.check(root, env={ccw.ESCAPE_ENV: "1"})[0] == 0


def test_allows_a_detached_head_inside_dev_itself(tmp_path, monkeypatch):
    """FALSE RED, closed. `_dev` can legitimately be detached: a conflicted rebase, a
    bisect, a checkout of an old SHA.

    The old code saw "motor + detached + a _dev exists" and blocked -- printing "commit
    from the _dev worktree instead" to someone who was already standing in _dev. A guard
    whose error message is impossible to obey teaches people to bypass it.

    Mutation: drop the `dev == root` check -> this test fails.
    """
    root = _motor(tmp_path)
    _fake_git(monkeypatch, branch=None, dev=root, worktrees=[root])

    assert ccw.check(root, env={})[0] == 0


def _201e_git(repo: Path, *args: str, env: dict[str, str] | None = None) -> str:
    """Before: repo is a toy repository and args is a Git operation.
    During: execute the operation with an explicit repository path.
    After: return trimmed stdout or fail the fixture setup.
    """
    run_env = env if env is not None else _git_env_without_repo_identity()
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        env=run_env,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def _201e_local_identity(repo: Path, key: str, value: str) -> None:
    """Before: repo is a toy repository.
    During: write one local identity value with Git scoped by -C.
    After: the toy repository has exactly that local value.
    """
    _201e_git(repo, "config", "--local", key, value)


def _201e_commit(
    repo: Path,
    rel: str,
    content: str,
    message: str,
    *,
    author: tuple[str, str] = ("Good", "good@example.invalid"),
    committer: tuple[str, str] | None = None,
) -> str:
    """Before: repo is initialized and has a local identity.
    During: create one commit with explicit author and committer environment.
    After: return the new commit SHA.
    """
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    _201e_git(repo, "add", "--", rel)
    commit_identity = committer or author
    env = _git_env_without_repo_identity()
    env.update(
        {
            "GIT_AUTHOR_NAME": author[0],
            "GIT_AUTHOR_EMAIL": author[1],
            "GIT_COMMITTER_NAME": commit_identity[0],
            "GIT_COMMITTER_EMAIL": commit_identity[1],
        }
    )
    _201e_git(repo, "commit", "-q", "-m", message, env=env)
    return _201e_git(repo, "rev-parse", "HEAD")


def _201e_motor(tmp_path: Path, *, commits: bool = True) -> tuple[Path, str]:
    """Before: tmp_path is an empty temporary directory.
    During: build a motor toy with local identity and optional good history.
    After: return the motor path and its last commit, or an empty SHA.
    """
    repo = tmp_path / "motor"
    repo.mkdir()
    (repo / "MANIFEST.distribute").write_text("motor\n", encoding="utf-8")
    _201e_git(repo, "init", "-q")
    _201e_local_identity(repo, "user.name", "Good")
    _201e_local_identity(repo, "user.email", "good@example.invalid")
    if not commits:
        return repo, ""
    sha = _201e_commit(repo, "MANIFEST.distribute", "motor\n", "manifest")
    sha = _201e_commit(repo, "one.txt", "1\n", "one")
    sha = _201e_commit(repo, "two.txt", "2\n", "two")
    sha = _201e_commit(repo, "three.txt", "3\n", "three")
    return repo, sha


def _201e_worktrees(tmp_path: Path) -> tuple[Path, Path, str]:
    """Before: tmp_path is empty.
    During: create a motor R and a linked branch worktree W.
    After: return R, W, and the good tip shared by both.
    """
    repo, tip = _201e_motor(tmp_path)
    worktree = tmp_path / "motor_worktree"
    _201e_git(repo, "worktree", "add", "-q", "-b", "candidate", str(worktree))
    return repo, worktree, tip


def test_201e_i01_correo_local_ajeno(tmp_path: Path, monkeypatch, capsys) -> None:
    """Before: both linked checkouts have the good local identity.
    During: change the email from W and run main from each checkout.
    After: both runs reject the foreign email and name both values.
    """
    repo, worktree, _ = _201e_worktrees(tmp_path)
    _201e_local_identity(worktree, "user.email", "a@b")
    monkeypatch.chdir(worktree)
    assert ccw.main() == 1
    first = capsys.readouterr().err
    monkeypatch.chdir(repo)
    assert ccw.main() == 1
    second = capsys.readouterr().err
    for message in (first, second):
        assert "a@b" in message
        assert "good@example.invalid" in message
        assert "user.name =" not in message


def test_201e_i02_nombre_local_ajeno(tmp_path: Path, monkeypatch, capsys) -> None:
    """Before: both linked checkouts have the good local identity.
    During: change the name from W and run main from each checkout.
    After: both runs reject the foreign name and name both values.
    """
    repo, worktree, _ = _201e_worktrees(tmp_path)
    _201e_local_identity(worktree, "user.name", "Other")
    monkeypatch.chdir(worktree)
    assert ccw.main() == 1
    first = capsys.readouterr().err
    monkeypatch.chdir(repo)
    assert ccw.main() == 1
    second = capsys.readouterr().err
    for message in (first, second):
        assert "Other" in message
        assert "Good" in message
        assert "user.email =" not in message


@pytest.mark.parametrize("case", ["buena", "sin_local", "sin_commits", "no_motor"])
def test_201e_i03_lo_legitimo_pasa(
    tmp_path: Path, monkeypatch, capsys, case: str
) -> None:
    """Before: case describes one permitted motor or non-motor shape.
    During: run the real guard main for that shape.
    After: the permitted shape returns zero and emits no error.
    """
    if case == "no_motor":
        repo, _ = _201e_motor(tmp_path)
        (repo / "MANIFEST.distribute").unlink()
        _201e_local_identity(repo, "user.email", "a@b")
    elif case == "sin_commits":
        repo, _ = _201e_motor(tmp_path, commits=False)
        _201e_local_identity(repo, "user.email", "a@b")
    else:
        repo, _ = _201e_motor(tmp_path)
        if case == "sin_local":
            _201e_git(repo, "config", "--local", "--unset", "user.name")
            _201e_git(repo, "config", "--local", "--unset", "user.email")
    monkeypatch.chdir(repo)
    assert ccw.main() == 0
    assert capsys.readouterr().err == ""


def test_201e_i04_sin_repositorio_no_se_da_por_bueno(
    tmp_path: Path, monkeypatch
) -> None:
    """Before: a marked directory is outside any repository.
    During: check its local identity with Git's ceiling set to the temporary parent.
    After: unreadable topology returns rc 2 with a diagnostic.
    """
    root = tmp_path / "not_repo"
    root.mkdir()
    (root / "MANIFEST.distribute").write_text("motor\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    code, message = ccw.check_local_identity(root)
    assert code == 2
    assert "git no responde" in message


@pytest.mark.parametrize("broken", ["config", "historial"])
def test_201e_i04_lectura_rota_no_se_da_por_buena(
    tmp_path: Path, monkeypatch, broken: str
) -> None:
    """Before: a motor toy has a readable good identity and history.
    During: make one selected Git read return an error.
    After: local identity checking fails closed with rc 2.
    """
    repo, _ = _201e_motor(tmp_path)
    original = ccw._git

    def broken_git(root: Path, *args: str) -> tuple[int, str]:
        if broken == "config" and args and args[0] == "config":
            return 3, ""
        if broken == "historial" and args and args[0] == "log":
            return 128, ""
        return original(root, *args)

    monkeypatch.setattr(ccw, "_git", broken_git)
    assert ccw.check_local_identity(repo)[0] == 2


def test_201e_i04_valor_vacio_es_ajeno(tmp_path: Path, monkeypatch, capsys) -> None:
    """Before: the motor has good history and a good local identity.
    During: set the local email to an explicit empty value and run main.
    After: the empty configured value is rejected as foreign.
    """
    repo, _ = _201e_motor(tmp_path)
    _201e_local_identity(repo, "user.email", "")
    monkeypatch.chdir(repo)
    assert ccw.main() == 1
    assert "user.email" in capsys.readouterr().err


def test_201e_i05_git_dir_heredado_no_engana(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """Before: W has a foreign email and O is a separate healthy repository.
    During: inherit O's GIT_DIR while running the guard in W.
    After: the guard ignores the inherited repository and names W's foreign email.
    """
    _repo, worktree, _ = _201e_worktrees(tmp_path)
    _201e_local_identity(worktree, "user.email", "a@b")
    other = tmp_path / "other"
    other.mkdir()
    _201e_git(other, "init", "-q")
    _201e_local_identity(other, "user.name", "Other")
    _201e_local_identity(other, "user.email", "other@example.invalid")
    _201e_commit(
        other,
        "o.txt",
        "o\n",
        "other",
        author=("Other", "other@example.invalid"),
    )
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.chdir(worktree)
    assert ccw.main() == 1
    assert "a@b" in capsys.readouterr().err


@pytest.mark.parametrize("role", ["autor", "confirmador"])
def test_201e_i06_ventana_nombra_cada_commit_ajeno(tmp_path: Path, role: str) -> None:
    """Before: a three-commit window has one foreign author or committer.
    During: inspect foreign identities against the good base identity.
    After: exactly one diagnostic names the foreign short SHA.
    """
    repo, base = _201e_motor(tmp_path)
    _201e_commit(repo, "good-before.txt", "b\n", "before")
    foreign = ("Bad", "bad@example.invalid")
    if role == "autor":
        _201e_commit(
            repo,
            "foreign.txt",
            "f\n",
            "foreign",
            author=foreign,
            committer=("Good", "good@example.invalid"),
        )
    else:
        _201e_commit(
            repo,
            "foreign.txt",
            "f\n",
            "foreign",
            author=("Good", "good@example.invalid"),
            committer=foreign,
        )
    _201e_commit(repo, "good-after.txt", "a\n", "after")
    lines = ccw.foreign_identities(repo, base, "HEAD")
    assert lines is not None
    assert len(lines) == 1
    foreign_sha = _201e_git(repo, "log", "--format=%h", "-3").splitlines()[1]
    assert lines[0].startswith(foreign_sha)


def test_201e_i06_correo_de_confirmador_vacio(tmp_path: Path) -> None:
    """Before: the motor has a one-commit window with an empty committer email.
    During: query foreign identities against the good base.
    After: one exact diagnostic is returned without raising.
    """
    repo, base = _201e_motor(tmp_path)
    _201e_commit(
        repo,
        "empty-committer.txt",
        "x\n",
        "empty committer",
        author=("Good", "good@example.invalid"),
        committer=("Good", ""),
    )
    lines = ccw.foreign_identities(repo, base, "HEAD")
    assert lines is not None
    assert len(lines) == 1
    assert "confirmado por Good <>" in lines[0]
