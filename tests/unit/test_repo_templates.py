"""The templates that spare git repositories never leak between tests."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from tests._repo_templates import RepoTemplates
from tests.conftest import SESSION_RUNTIME_ROOT
from tests.unit import test_close_pipeline as close


def _git(root: Path, *args: str) -> str:
    """Before: ``root`` is a repository.
    During: run git there and fail on a non-zero exit.
    After: return its standard output without the final newline.
    """
    return subprocess.run(
        ["git", *args], cwd=root, check=True, capture_output=True, encoding="utf-8"
    ).stdout.strip()


def _small(root: Path) -> None:
    """Before: ``root`` is an empty template folder.
    During: write one file in a subfolder and leave another folder empty.
    After: the template has something to change, delete and add to.
    """
    (root / "repo" / "empty").mkdir(parents=True)
    (root / "repo" / "a.txt").write_text("aaa", encoding="utf-8")


def _same_size(repo: Path) -> None:
    """Before: ``a.txt`` holds three letters.
    During: write three others and put the old times back.
    After: only the content gives the change away.
    """
    path = repo / "a.txt"
    old = path.stat()
    path.write_text("bbb", encoding="utf-8")
    os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))


@pytest.mark.parametrize(
    ("change", "name"),
    [
        (_same_size, "repo/a.txt"),
        (lambda repo: (repo / "a.txt").unlink(), "repo/a.txt"),
        (lambda repo: (repo / "new.txt").touch(), "repo/new.txt"),
        (lambda repo: (repo / "empty").rmdir(), "repo/empty"),
    ],
    ids=["same_size", "deleted", "added", "folder"],
)
def test_a_changed_template_is_never_copied(tmp_path, change, name):
    """Before: one copy was already handed out.
    During: change the template itself and ask for another copy.
    After: the failure names the path and nothing is copied.
    """
    templates = RepoTemplates("test-")
    root = templates.copy("k", _small, tmp_path / "first")
    assert root.parent == SESSION_RUNTIME_ROOT / "factory"
    change(root / "repo")
    with pytest.raises(AssertionError, match=name):
        templates.copy("k", _small, tmp_path / "second")
    assert not (tmp_path / "second").exists()


def test_each_key_is_built_once_and_a_failed_build_is_not_kept(tmp_path):
    """Before: the first build writes half a template and breaks.
    During: ask again for the same key twice and for another key once.
    After: the broken one is built again, the good one only once per key.
    """
    templates = RepoTemplates("test-")
    calls = []

    def build(root: Path) -> None:
        """Before: ``calls`` counts the previous builds.
        During: break the first one halfway.
        After: the rest leave a complete template.
        """
        calls.append(root)
        _small(root)
        if len(calls) == 1:
            raise OSError("halfway")

    with pytest.raises(OSError, match="halfway"):
        templates.copy("k", build, tmp_path / "0")
    for number, key in enumerate(("k", "k", "other"), start=1):
        templates.copy(key, build, tmp_path / str(number))
        assert (tmp_path / str(number) / "repo" / "a.txt").read_text() == "aaa"
    assert len(calls) == 3


def test_published_copies_share_nothing(tmp_path):
    """Before: two tests ask for the pair of published repositories.
    During: commit and push in the first copy of each repository.
    After: the second copy and its remote stay as built, each origin is its
        own remote, and no file names the template.
    """
    one, two = tmp_path / "one", tmp_path / "two"
    first = close._remote_repositories(one)
    second = close._remote_repositories(two)
    template = close._TEMPLATES.built["remotes"][0]
    close._context(tmp_path / "plain")
    plain = close._TEMPLATES.built["context"][0]
    for index, name in enumerate(("motor", "destino")):
        before = _git(second[index], "rev-parse", "HEAD")
        assert _git(first[index], "status", "--porcelain", "-uno") == ""
        new = close._commit(first[index], "only here")
        _git(first[index], "push", "origin", "main")
        assert _git(first[2][name], "rev-parse", "main") == new != before
        assert _git(second[2][name], "rev-parse", "main") == before
        assert _git(second[index], "rev-parse", "HEAD") == before
    for copy, (motor, destino, remotes) in ((one, first), (two, second)):
        for repo in (motor, destino):
            url = _git(repo, "config", "remote.origin.url")
            assert Path(url) == remotes[repo.name] == copy / f"{repo.name}.bare"
    for path in (p for p in tmp_path.rglob("*") if p.is_file()):
        content = path.read_bytes()
        assert not [t for t in (template, plain) if t.name.encode() in content], path
    close._TEMPLATES.copy("remotes", close._build_remote_repositories, tmp_path / "3")
