from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from scripts.flight import p7_common

from tests.conftest import _rmtree_robust


def _write_list(path: Path, entries: list[dict[str, object]]) -> str:
    path.write_text(
        "\n".join(json.dumps(item, sort_keys=True) for item in entries) + "\n",
        encoding="utf-8",
    )
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_manifiesto_arbol(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("alpha", encoding="utf-8")
    nested = tmp_path / "nested"
    nested.mkdir()
    (nested / "b.txt").write_text("beta", encoding="utf-8")
    manifest = p7_common.manifest_of_tree(tmp_path)
    assert [row["rel"] for row in manifest] == ["a.txt", "nested/b.txt"]
    assert all(set(row) == {"rel", "size", "mtime", "sha256"} for row in manifest)
    assert manifest[0]["size"] == (tmp_path / "a.txt").stat().st_size
    assert manifest[0]["mtime"] == (tmp_path / "a.txt").stat().st_mtime
    assert manifest[0]["sha256"] == p7_common.sha256_file(tmp_path / "a.txt")
    assert p7_common.verify_manifest_entries(tmp_path, manifest) is None


def test_walk_files_no_links_fails_closed_on_unreadable_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before: a child directory raises while ``os.walk`` lists it.
    During: enumerate a temporary tree with that child made unreadable.
    After: raise ``ArchiveError`` instead of returning a shortened list.
    """
    secret = tmp_path / "secret"
    secret.mkdir()
    (tmp_path / "visible.txt").write_text("visible", encoding="utf-8")
    (secret / "hidden.txt").write_text("hidden", encoding="utf-8")
    real_scandir = p7_common.os.scandir

    def deny_secret(path: object, *args: object, **kwargs: object) -> object:
        if Path(path).resolve() == secret.resolve():
            raise PermissionError("simulated unreadable child")
        return real_scandir(path, *args, **kwargs)

    monkeypatch.setattr(p7_common.os, "scandir", deny_secret)

    with pytest.raises(p7_common.ArchiveError, match="no se pudo listar"):
        p7_common.walk_files_no_links(tmp_path)


def test_guardas_locks(tmp_path: Path) -> None:
    lock = tmp_path / "p7.lock"
    with pytest.raises(p7_common.ArchiveError):
        p7_common.acquire_lock(lock, pid=os.getpid(), cwd=str(tmp_path / "missing"))
    lock.write_text(
        json.dumps({"pid": 999999999, "cwd": str(tmp_path)}), encoding="utf-8"
    )
    p7_common.acquire_lock(lock, pid=os.getpid(), cwd=str(tmp_path))
    assert p7_common.lock_is_held(lock)
    with pytest.raises(p7_common.ArchiveError):
        p7_common.acquire_lock(lock, pid=os.getpid(), cwd=str(tmp_path))
    p7_common.release_lock(lock)
    assert not lock.exists()


def test_pid_alive_nt_sin_tasklist_es_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(p7_common.os, "name", "nt")
    monkeypatch.setattr(p7_common.shutil, "which", lambda _name: None)

    def unexpected_kill(*_args: object) -> None:
        raise AssertionError("os.kill no debe usarse en Windows sin tasklist")

    monkeypatch.setattr(p7_common.os, "kill", unexpected_kill)
    assert p7_common._pid_alive(424242) is True


def test_reparse_point_real_no_se_sigue(tmp_path: Path) -> None:
    if os.name != "nt":
        pytest.skip("junction requiere Windows")
    target = tmp_path / "target"
    target.mkdir()
    (target / "inside.txt").write_text("x", encoding="utf-8")
    junction = tmp_path / "junction"
    result = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(junction), str(target)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=10,
    )
    if result.returncode != 0:
        pytest.fail(result.stderr or result.stdout)
    try:
        assert p7_common.is_reparse_or_link(junction)
        assert all(
            "junction" not in str(path)
            for path in p7_common.walk_files_no_links(tmp_path)
        )
    finally:
        subprocess.run(
            ["cmd", "/c", "rmdir", str(junction)],
            check=False,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )


def test_cuadre_bidireccional(tmp_path: Path) -> None:
    family = "arranques"
    root = tmp_path / family
    root.mkdir()
    (root / "real.zip").write_text("real", encoding="utf-8")
    (root / "real.manifest.json").write_text("manifest", encoding="utf-8")
    rows = [
        {
            "status": "ARCHIVADO",
            "family": family,
            "zip": str(root / "ghost.zip"),
            "manifest": str(root / "ghost.manifest.json"),
        }
    ]
    findings = p7_common.reconcile_index(tmp_path, rows, family)
    assert findings == [
        "fila_sin_fichero: ghost.manifest.json",
        "fila_sin_fichero: ghost.zip",
        "fichero_sin_fila: real.manifest.json",
        "fichero_sin_fila: real.zip",
    ]


def test_cuadre_normaliza_rutas_y_filtra_familia(tmp_path: Path) -> None:
    family_root = tmp_path / "A"
    family_root.mkdir()
    (family_root / "real.zip").write_text("real", encoding="utf-8")
    (family_root / "real.manifest.json").write_text("manifest", encoding="utf-8")
    rows = [
        {
            "status": "ARCHIVADO",
            "family": "b",
            "zip": str(tmp_path / "b" / "other.zip"),
            "manifest": str(tmp_path / "b" / "other.manifest.json"),
        },
        {
            "status": "ARCHIVADO",
            "family": "A",
            "zip": str(tmp_path / "A" / ".." / "A" / "real.zip"),
            "manifest": "A/real.manifest.json",
        },
    ]
    assert p7_common.reconcile_index(tmp_path, rows, "A") == []


def test_cuadre_ignora_retirado_sin_archivo(tmp_path: Path) -> None:
    rows = [
        {
            "status": "RETIRADO_SIN_ARCHIVO",
            "family": "A",
            "list_sha256": "a" * 64,
            "entries": [],
        }
    ]
    assert p7_common.reconcile_index(tmp_path, rows, "A") == []


def test_lista_aprobada_hash_y_entrada(tmp_path: Path) -> None:
    payload = tmp_path / "item.txt"
    payload.write_text("approved", encoding="utf-8")
    entry = {
        "rel": "item.txt",
        "sha256": p7_common.sha256_file(payload),
        "mtime": payload.stat().st_mtime,
        "size": payload.stat().st_size,
    }
    approved = tmp_path / "approved.jsonl"
    list_hash = _write_list(approved, [entry])
    entries = p7_common.load_approved_list(approved, list_hash)
    p7_common.verify_list_entries(entries, tmp_path)
    payload.write_text("tampered", encoding="utf-8")
    with pytest.raises(p7_common.ArchiveError):
        p7_common.verify_list_entries(entries, tmp_path)


def test_manifest_discrepancy_aborts_on_first_change(tmp_path: Path) -> None:
    path = tmp_path / "x.txt"
    path.write_text("before", encoding="utf-8")
    manifest = p7_common.manifest_of_tree(tmp_path)
    path.write_text("after", encoding="utf-8")
    with pytest.raises(p7_common.ArchiveError, match="discrepante"):
        p7_common.verify_manifest_entries(tmp_path, manifest)


def test_git_tracked_files_strictly_rejects_non_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    origin = tmp_path / "not-a-repo"
    origin.mkdir()
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    with pytest.raises(p7_common.ArchiveError, match=r"git ls-files fallo \(rc=128\)"):
        p7_common.git_tracked_files(origin)


def test_git_tracked_files_or_empty_accepts_only_non_repo_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    origin = tmp_path / "not-a-repo"
    origin.mkdir()
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    assert p7_common.git_tracked_files_or_empty_if_no_repo(origin) == set()


def test_git_tracked_files_or_empty_forces_locale_and_inherits_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, object] = {}

    def fake_run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        captured.update(kwargs)
        return subprocess.CompletedProcess(args, 0, stdout="tracked\\path\0", stderr="")

    monkeypatch.setattr(p7_common.shutil, "which", lambda _name: "git")
    monkeypatch.setattr(p7_common.subprocess, "run", fake_run)
    monkeypatch.setenv("P7_TEST_INHERITED", "yes")

    assert p7_common.git_tracked_files_or_empty_if_no_repo(tmp_path) == {"tracked/path"}
    env = captured["env"]
    is_dict = isinstance(env, dict)
    assert is_dict
    assert env["LC_ALL"] == "C"
    assert env["LANGUAGE"] == "C"
    assert env["P7_TEST_INHERITED"] == "yes"


def test_git_tracked_files_or_empty_rejects_hanging_gitfile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    origin = tmp_path / "origin"
    origin.mkdir()
    git_entry = origin / ".git"
    git_entry.write_text("gitdir: missing-worktree", encoding="utf-8")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))

    with pytest.raises(
        p7_common.ArchiveError,
        match=re.escape(f".git presente pero git no lo reconoce: {git_entry}"),
    ):
        p7_common.git_tracked_files_or_empty_if_no_repo(origin)


@pytest.mark.parametrize(
    "stderr_template",
    [
        pytest.param(
            "fatal: not a git repository: {git_entry}",
            id="git-2.53.0-literal",
        ),
        pytest.param(
            "fatal: gitfile does not point to a valid repository: {git_entry}",
            id="git-2.56.1-literal",
        ),
    ],
)
def test_git_tracked_files_or_empty_rejects_hanging_gitfile_both_git_literals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stderr_template: str
) -> None:
    origin = tmp_path / "origin"
    origin.mkdir()
    git_entry = origin / ".git"
    git_entry.write_text("gitdir: missing-worktree", encoding="utf-8")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    stderr = stderr_template.format(git_entry=git_entry)
    monkeypatch.setattr(
        p7_common,
        "_git",
        lambda *_args, **_kwargs: subprocess.CompletedProcess(
            [], 128, stdout="", stderr=stderr
        ),
    )
    with pytest.raises(
        p7_common.ArchiveError,
        match=re.escape(f".git presente pero git no lo reconoce: {git_entry}"),
    ):
        p7_common.git_tracked_files_or_empty_if_no_repo(origin)


def test_git_tracked_files_or_empty_rejects_dubious_ownership_with_gitfile_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    origin = tmp_path / "origin"
    origin.mkdir()
    git_entry = origin / ".git"
    git_entry.write_text("gitdir: missing-worktree", encoding="utf-8")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    monkeypatch.setattr(
        p7_common,
        "_git",
        lambda *_args, **_kwargs: subprocess.CompletedProcess(
            [],
            128,
            stdout="",
            stderr="fatal: detected dubious ownership in repository",
        ),
    )
    with pytest.raises(
        p7_common.ArchiveError,
        match=r"^git ls-files fallo \(rc=128\)$",
    ):
        p7_common.git_tracked_files_or_empty_if_no_repo(origin)


def test_git_tracked_files_or_empty_uses_gitfile_check_with_full_diagnostic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    origin = tmp_path / "origin"
    origin.mkdir()
    git_entry = origin / ".git"
    git_entry.write_text("gitdir: missing-worktree", encoding="utf-8")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    monkeypatch.setattr(p7_common.shutil, "which", lambda _name: "git")

    def fake_run(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            [],
            128,
            stdout="",
            stderr="fatal: not a git repository (or any of the parent directories): .git",
        )

    monkeypatch.setattr(p7_common.subprocess, "run", fake_run)

    with pytest.raises(
        p7_common.ArchiveError,
        match=re.escape(f".git presente pero git no lo reconoce: {git_entry}"),
    ):
        p7_common.git_tracked_files_or_empty_if_no_repo(origin)


@pytest.mark.parametrize("broken_kind", ["empty", "no-head", "no-objects"])
def test_git_tracked_files_or_empty_rejects_broken_git_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, broken_kind: str
) -> None:
    origin = tmp_path / "origin"
    origin.mkdir()
    (origin / "tracked.txt").write_text("tracked", encoding="utf-8")
    subprocess.run(["git", "-C", str(origin), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(origin), "add", "tracked.txt"], check=True)
    git_entry = origin / ".git"
    if broken_kind == "empty":
        assert _rmtree_robust(git_entry)
        git_entry.mkdir()
    elif broken_kind == "no-head":
        (git_entry / "HEAD").unlink()
    else:
        assert _rmtree_robust(git_entry / "objects")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))

    with pytest.raises(
        p7_common.ArchiveError,
        match=re.escape(f".git presente pero git no lo reconoce: {git_entry}"),
    ):
        p7_common.git_tracked_files_or_empty_if_no_repo(origin)


@pytest.mark.parametrize("relative_origin", [False, True])
@pytest.mark.parametrize("git_kind", ["directory", "gitfile"])
def test_git_tracked_files_or_empty_rejects_broken_parent_metadata(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    relative_origin: bool,
    git_kind: str,
) -> None:
    parent = tmp_path / "parent"
    origin = parent / "origin"
    origin.mkdir(parents=True)
    git_entry = parent / ".git"
    if git_kind == "directory":
        git_entry.mkdir()
        (git_entry / "config").write_text("broken", encoding="utf-8")
        (git_entry / "HEAD").unlink(missing_ok=True)
    else:
        git_entry.write_text("gitdir: missing-parent-worktree", encoding="utf-8")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    project_root = origin
    if relative_origin:
        monkeypatch.chdir(tmp_path)
        project_root = Path("parent") / "origin"

    with pytest.raises(
        p7_common.ArchiveError,
        match=re.escape(f".git presente pero git no lo reconoce: {git_entry}"),
    ):
        p7_common.git_tracked_files_or_empty_if_no_repo(project_root)


def test_git_tracked_files_or_empty_stops_before_ceiling_git_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ceiling = tmp_path / "ceiling"
    origin = ceiling / "origin"
    origin.mkdir(parents=True)
    (ceiling / ".git").mkdir()
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(ceiling))

    assert p7_common.git_tracked_files_or_empty_if_no_repo(origin) == set()


def test_git_tracked_files_or_empty_uses_later_ceiling_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ceiling = tmp_path / "ceiling"
    origin = ceiling / "origin"
    origin.mkdir(parents=True)
    (ceiling / ".git").mkdir()
    missing = tmp_path / "missing-ceiling"
    monkeypatch.setenv(
        "GIT_CEILING_DIRECTORIES", os.pathsep.join((str(missing), str(ceiling)))
    )

    assert p7_common.git_tracked_files_or_empty_if_no_repo(origin) == set()


def test_git_tracked_files_or_empty_ignores_relative_ceiling_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent = tmp_path / "parent"
    origin = parent / "origin"
    origin.mkdir(parents=True)
    git_entry = parent / ".git"
    git_entry.mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(
        "GIT_CEILING_DIRECTORIES", os.pathsep.join(("parent", str(tmp_path.parent)))
    )

    with pytest.raises(
        p7_common.ArchiveError,
        match=re.escape(f".git presente pero git no lo reconoce: {git_entry}"),
    ):
        p7_common.git_tracked_files_or_empty_if_no_repo(Path("parent") / "origin")


def test_git_tracked_files_or_empty_requires_full_non_repo_diagnostic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    origin = tmp_path / "origin"
    origin.mkdir()
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    monkeypatch.setattr(p7_common.shutil, "which", lambda _name: "git")

    def fake_run(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            [],
            128,
            stdout="",
            stderr="fatal: not a git repository: /missing/gitdir",
        )

    monkeypatch.setattr(p7_common.subprocess, "run", fake_run)

    with pytest.raises(p7_common.ArchiveError, match=r"git ls-files fallo \(rc=128\)"):
        p7_common.git_tracked_files_or_empty_if_no_repo(origin)


def test_git_tracked_files_or_empty_preserves_unrelated_git_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    origin = tmp_path / "origin"
    origin.mkdir()
    subprocess.run(["git", "-C", str(origin), "init", "-q"], check=True)
    monkeypatch.setattr(
        p7_common,
        "_git",
        lambda *_args, **_kwargs: subprocess.CompletedProcess(
            [],
            1,
            stdout="",
            stderr="fatal: detected dubious ownership in repository",
        ),
    )

    with pytest.raises(
        p7_common.ArchiveError,
        match=r"^git ls-files fallo \(rc=1\)$",
    ):
        p7_common.git_tracked_files_or_empty_if_no_repo(origin)


def test_ttl_only_generates_candidates(tmp_path: Path) -> None:
    path = tmp_path / "candidate.txt"
    path.write_text("keep", encoding="utf-8")
    before = path.read_bytes()
    candidates = p7_common.classify_candidates(
        [{"rel": "candidate.txt", "mtime": 0}],
        now=10 * 86400,
        ttl_dias=7,
        min_age_segundos=0,
    )
    assert candidates == [{"rel": "candidate.txt", "mtime": 0}]
    assert path.read_bytes() == before


def test_classify_candidates_respects_threshold_and_exact_boundaries() -> None:
    now = 1_000_000.0
    threshold = 7 * 86400
    entries = [
        {"rel": "recent", "mtime": now - (threshold - 1)},
        {"rel": "exact", "mtime": now - threshold},
        {"rel": "old", "mtime": now - (threshold + 1)},
    ]
    assert p7_common.classify_candidates(
        entries, now=now, ttl_dias=7, min_age_segundos=0
    ) == [entries[1], entries[2]]

    longer_threshold = 200_000
    longer_entries = [
        {"rel": "below-min", "mtime": now - (longer_threshold - 1)},
        {"rel": "at-min", "mtime": now - longer_threshold},
    ]
    assert p7_common.classify_candidates(
        longer_entries, now=now, ttl_dias=1, min_age_segundos=longer_threshold
    ) == [longer_entries[1]]


def test_archive_script_imports_from_neutral_cwd(tmp_path: Path) -> None:
    project = tmp_path / "project"
    arranques = project / "orchestrator_pipeline" / "arranques"
    arranques.mkdir(parents=True)
    (arranques / "ARRANQUE_subproceso.md").write_text("x\n", encoding="utf-8")
    collaboration = project / ".agent" / "collaboration"
    collaboration.mkdir(parents=True)
    (collaboration / "backlog.md").write_text("", encoding="utf-8")
    subprocess.run(["git", "-C", str(project), "init", "-q"], check=True)
    script = Path(__file__).resolve().parents[2] / "scripts" / "archive_arranques.py"
    result = subprocess.run(
        [
            sys.executable,
            str(script),
            "--project-root",
            str(project),
            "--dry-run",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "denominador: 1" in result.stdout


def test_p7_loaders_funcionan_en_python_aislado_desde_cwd_externo(
    tmp_path: Path,
) -> None:
    repo_root = Path(__file__).resolve().parents[2]
    common_path = repo_root / "scripts" / "flight" / "p7_common.py"
    retire_path = repo_root / "scripts" / "flight" / "p7_retire.py"
    script_path = tmp_path / "isolated_loader.py"
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    script_path.write_text(
        """
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import sys


def load(name: str, path: Path):
    spec = spec_from_file_location(name, path)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


common = load("p7_common_by_path", Path(sys.argv[1]))
retire = load("p7_retire_by_path", Path(sys.argv[2]))
raise SystemExit(retire.main(["--help"]))
""".lstrip(),
        encoding="utf-8",
    )
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            str(script_path),
            str(common_path),
            str(retire_path),
        ],
        cwd=str(outside_dir),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode in (0, 2), result.stderr
    assert "Traceback" not in result.stderr


def test_archive_arranques_reusa_p7_common_sin_retirada_duplicada() -> None:
    script = Path(__file__).resolve().parents[2] / "scripts" / "archive_arranques.py"
    tree = ast.parse(script.read_text(encoding="utf-8"))
    shared = {
        "sha256_file",
        "root_files",
        "append_rows_atomic",
        "git_dirty_names",
        "git_tracked_files",
        "manifest_of_tree",
        "verify_manifest_entries",
        "is_reparse_or_link",
        "walk_files_no_links",
        "load_jsonl_index",
        "write_jsonl_index_atomic",
        "reconcile_index",
        "acquire_lock",
        "release_lock",
        "lock_is_held",
        "load_approved_list",
        "verify_list_entries",
        "assert_no_link_ancestors",
        "classify_candidates",
    }
    assert any(
        isinstance(node, ast.ImportFrom) and node.module == "scripts.flight.p7_common"
        for node in tree.body
    )
    defined = {
        node.name
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    assert not defined & shared
    assert not any(
        isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and __import__("re").match(r"^(retire|apply_|remove_|purge_)", node.name)
        for node in tree.body
    )


def _624a_try_acquire_lock(path: Path, cwd: Path) -> str:
    """Before: ``path`` contains a competing P7 lock.
    During: try acquisition and capture only the expected ArchiveError.
    After: return ``tomado`` or the rejection text for the caller to assert.
    """
    try:
        p7_common.acquire_lock(path, pid=os.getpid(), cwd=str(cwd))
    except p7_common.ArchiveError as exc:
        return str(exc)
    return "tomado"


def _624a_doble(ident, tarda, returncode, stdout, stderr=""):
    """Before: receive one identified synthetic subprocess response.
    During: build a timeout-aware run double and record every invocation.
    After: return ``(run, calls)`` with failures prefixed by ``ident``.
    """
    import subprocess as real_subprocess
    import types

    calls = []

    def run(*args, **kwargs):
        timeout = kwargs.get("timeout")
        calls.append((args, kwargs))
        if timeout is None:
            raise AssertionError(f"{ident} falta timeout")
        if timeout < tarda:
            raise real_subprocess.TimeoutExpired(args[0], timeout)
        return types.SimpleNamespace(
            returncode=returncode, stdout=stdout, stderr=stderr
        )

    return run, calls


def _624a_cerrojo(tmp_path: Path) -> Path:
    """Before: ``tmp_path`` is an isolated P7 test directory.
    During: write the competing lock owned by PID 4242.
    After: return the lock path for the acquisition scenario.
    """
    lock = tmp_path / "p7.lock"
    lock.write_text(json.dumps({"pid": 4242, "cwd": str(tmp_path)}), encoding="utf-8")
    return lock


def _624a_pon_tasklist(monkeypatch, run) -> None:
    """Before: ``run`` is a timeout-aware tasklist double.
    During: replace only p7_common's OS, shutil, and subprocess bindings.
    After: the Windows tasklist branch is ready without changing process globals.
    """
    import subprocess as real_subprocess
    import types

    from tests._seam_helpers import _OsNameShim

    monkeypatch.setattr(p7_common, "os", _OsNameShim("nt"))
    monkeypatch.setattr(
        p7_common,
        "shutil",
        types.SimpleNamespace(which=lambda _name: "tasklist"),
    )
    monkeypatch.setattr(
        p7_common,
        "subprocess",
        types.SimpleNamespace(
            run=run,
            TimeoutExpired=real_subprocess.TimeoutExpired,
            SubprocessError=real_subprocess.SubprocessError,
        ),
    )


def test_624a_a03_muerto_con_consulta_lenta_se_recupera(tmp_path: Path, monkeypatch):
    """Before: PID 4242 is absent after a 50-second tasklist probe.
    During: acquire the existing lock through a timeout-aware Windows seam.
    After: replace it with the current PID and prove one probe call.
    """
    lock = _624a_cerrojo(tmp_path)
    run, calls = _624a_doble(
        "a-03",
        50,
        0,
        "INFO: No tasks are running which match the specified criteria.\n",
    )
    _624a_pon_tasklist(monkeypatch, run)

    result = _624a_try_acquire_lock(lock, tmp_path)
    payload = json.loads(lock.read_text(encoding="utf-8"))

    assert result == "tomado", f"a-03 resultado visto: {result!r}"
    assert payload["pid"] == os.getpid(), f"a-03 pid visto: {payload['pid']}"
    assert len(calls) == 1, f"a-03 llamadas vistas: {len(calls)}"


def test_624a_a04_sin_respuesta_no_se_roba(tmp_path: Path, monkeypatch):
    """Before: PID 4242 cannot be classified after a 1000-second probe.
    During: attempt acquisition with a timeout-aware Windows tasklist seam.
    After: reject the takeover, preserve 4242, and prove one probe call.
    """
    lock = _624a_cerrojo(tmp_path)
    run, calls = _624a_doble("a-04", 1000, 0, "")
    _624a_pon_tasklist(monkeypatch, run)

    result = _624a_try_acquire_lock(lock, tmp_path)
    payload = json.loads(lock.read_text(encoding="utf-8"))

    assert "lock retenido por PID 4242" in result, f"a-04 resultado visto: {result!r}"
    assert payload["pid"] == 4242, f"a-04 pid visto: {payload['pid']}"
    assert len(calls) == 1, f"a-04 llamadas vistas: {len(calls)}"


@pytest.mark.parametrize("with_text", [False, True], ids=["sin_texto", "con_texto"])
def test_624a_a08_error_no_es_muerto(tmp_path: Path, monkeypatch, with_text: bool):
    """Before: tasklist returns rc 1 with either empty or error text.
    During: attempt acquisition through the Windows process-table seam.
    After: reject the lock owner and prove one probe call in each variant.
    """
    lock = _624a_cerrojo(tmp_path)
    text = "tasklist error" if with_text else ""
    run, calls = _624a_doble("a-08", 0, 1, text, text)
    _624a_pon_tasklist(monkeypatch, run)

    result = _624a_try_acquire_lock(lock, tmp_path)
    payload = json.loads(lock.read_text(encoding="utf-8"))

    assert "lock retenido por PID 4242" in result, f"a-08 resultado visto: {result!r}"
    assert payload["pid"] == 4242, f"a-08 pid visto: {payload['pid']}"
    assert len(calls) == 1, f"a-08 llamadas vistas: {len(calls)}"
