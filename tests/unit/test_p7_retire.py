from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
import zipfile
from pathlib import Path

import pytest
from scripts.flight import archive_tree, p7_common, p7_retire

from tests import _process_probe
from tests.conftest import _rmtree_robust


ORIGINAL_PROCESS_ROWS = archive_tree._process_rows


@pytest.fixture(autouse=True)
def _lista_vacia(monkeypatch: pytest.MonkeyPatch) -> None:
    """Before: tests should not query the host process table by default.
    During: replace the production process-row probe with an empty result.
    After: each test starts with process-list access isolated from the host.
    """
    monkeypatch.setattr(archive_tree, "_process_rows", lambda: [])


@pytest.fixture
def lista_real(_lista_vacia: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """Before: a test needs real process visibility and broad timeout limits.
    During: restore the production probe and widen only its test deadlines.
    After: the test can wait for a loaded host without changing the program.
    """
    monkeypatch.setattr(archive_tree, "_process_rows", ORIGINAL_PROCESS_ROWS)
    monkeypatch.setattr(archive_tree, "PROCESS_LIST_TIMEOUTS_S", (300, 300))


def _git(root: Path, *args: str) -> None:
    result = subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr


def _fixture(
    tmp_path: Path, *, commit: bool = False
) -> tuple[Path, Path, dict[str, object], str, Path]:
    origin = tmp_path / "origin"
    origin.mkdir(parents=True)
    source = origin / "old.md"
    source.write_text("old bytes", encoding="utf-8")
    _git(origin, "init", "-q")
    _git(origin, "config", "user.email", "test@example.com")
    _git(origin, "config", "user.name", "test")
    if commit:
        _git(origin, "add", "old.md")
        _git(origin, "commit", "-q", "-m", "fixture")
    entry = {
        "rel": "old.md",
        "size": source.stat().st_size,
        "mtime": source.stat().st_mtime,
        "sha256": p7_common.sha256_file(source),
    }
    approved = tmp_path / "approved.jsonl"
    approved.write_text(json.dumps(entry, sort_keys=True) + "\n", encoding="utf-8")
    digest = hashlib.sha256(approved.read_bytes()).hexdigest()
    return origin, tmp_path / "archive", entry, digest, approved


def _args(
    origin: Path, archive: Path, digest: str, approved: Path, *extra: str
) -> list[str]:
    return [
        "--archive-root",
        str(archive),
        "--family",
        "arranques",
        "--origin",
        str(origin),
        "--list",
        str(approved),
        "--list-sha256",
        digest,
        *extra,
    ]


def _args_family(
    origin: Path,
    archive: Path,
    digest: str,
    approved: Path,
    family: str,
    *extra: str,
) -> list[str]:
    args = _args(origin, archive, digest, approved, *extra)
    args[args.index("arranques")] = family
    return args


def _write_list(path: Path, entries: list[dict[str, object]]) -> str:
    path.write_text(
        "\n".join(json.dumps(item, sort_keys=True) for item in entries) + "\n",
        encoding="utf-8",
    )
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _sin_archivo_fixture(
    tmp_path: Path,
    *,
    git_repo: bool = True,
) -> tuple[Path, Path, list[dict[str, object]], str, Path, list[Path]]:
    origin = tmp_path / "origin"
    origin.mkdir(parents=True)
    provenance = tmp_path / "live-base"
    provenance.write_text("live base", encoding="utf-8")
    paths = [origin / "derived-a.txt", origin / "derived-b.txt"]
    paths[0].write_text("derived a", encoding="utf-8")
    paths[1].write_text("derived b", encoding="utf-8")
    if git_repo:
        _git(origin, "init", "-q")
    entries = [
        {
            "rel": path.name,
            "size": path.stat().st_size,
            "mtime": path.stat().st_mtime,
            "sha256": p7_common.sha256_file(path),
            "procedencia": str(provenance.resolve()),
            "ticket": "WOT-2026-240b",
        }
        for path in paths
    ]
    approved = tmp_path / "approved-sin-archivo.jsonl"
    digest = _write_list(approved, entries)
    return origin, tmp_path / "archive", entries, digest, approved, paths


def _capture_main(
    capsys: pytest.CaptureFixture[str], args: list[str]
) -> tuple[int, str, str]:
    rc = p7_retire.main(args)
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


def _sin_archivo_args(
    origin: Path,
    archive: Path,
    digest: str,
    approved: Path,
    *extra: str,
) -> list[str]:
    return [
        *_args(origin, archive, digest, approved),
        "--clase",
        "copia_derivada_base_viva",
        *extra,
    ]


def test_lista_aprobada(tmp_path: Path) -> None:
    origin, archive, _, digest, approved = _fixture(tmp_path)
    archive.mkdir()
    assert p7_retire.main(_args(origin, archive, "0" * 64, approved)) == 1
    assert not (archive / "index.jsonl").exists()
    original = approved.read_bytes()
    approved.write_bytes(original + b"\n")
    assert p7_retire.main(_args(origin, archive, digest, approved)) == 1
    entry = json.loads(original.decode("utf-8"))
    entry["sha256"] = "0" * 64
    approved.write_text(json.dumps(entry) + "\n", encoding="utf-8")
    altered_digest = hashlib.sha256(approved.read_bytes()).hexdigest()
    assert p7_retire.main(_args(origin, archive, altered_digest, approved)) == 1
    approved.write_bytes(original)
    assert p7_retire.main(_args(origin, archive, digest, approved)) == 0
    assert origin.joinpath("old.md").exists()


@pytest.mark.parametrize(
    "extra",
    [
        ("--apply-retire-sin-archivo",),
        ("--apply-retire-sin-archivo", "--clase", "otra"),
        ("--apply-retire-sin-archivo", "--apply-archive"),
        ("--apply-retire-sin-archivo", "--apply-retire"),
        ("--apply-retire-sin-archivo", "--dry-run"),
    ],
)
def test_retire_sin_archivo_exige_clase_y_es_excluyente(
    tmp_path: Path, extra: tuple[str, ...]
) -> None:
    origin, archive, _entries, digest, approved, paths = _sin_archivo_fixture(tmp_path)
    archive.mkdir()
    assert p7_retire.main(_args(origin, archive, digest, approved, *extra)) == 2
    assert all(path.exists() for path in paths)


def test_retire_sin_archivo_borra_sin_zip_y_registra_una_fila(
    tmp_path: Path,
) -> None:
    origin, archive, entries, digest, approved, paths = _sin_archivo_fixture(tmp_path)
    archive.mkdir()
    assert (
        p7_retire.main(
            _sin_archivo_args(
                origin,
                archive,
                digest,
                approved,
                "--apply-retire-sin-archivo",
            )
        )
        == 0
    )
    assert all(not path.exists() for path in paths)
    assert list(archive.rglob("*.zip")) == []
    assert list(archive.rglob("*.manifest.json")) == []
    rows = p7_common.load_jsonl_index(archive / "index.jsonl")
    assert len(rows) == 1
    row = rows[0]
    assert row["status"] == "RETIRADO_SIN_ARCHIVO"
    assert row["list_sha256"] == digest
    assert row["entries"] == [
        {
            "path": str(path),
            "size": entry["size"],
            "sha256": entry["sha256"],
            "procedencia": entry["procedencia"],
            "ticket": entry["ticket"],
            "status": "RETIRADA",
        }
        for path, entry in zip(paths, entries, strict=True)
    ]


def test_retire_sin_archivo_no_git_borra_y_registra_ambas_entradas(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    origin, archive, _entries, digest, approved, paths = _sin_archivo_fixture(
        tmp_path, git_repo=False
    )
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    archive.mkdir()

    assert (
        p7_retire.main(
            _sin_archivo_args(
                origin,
                archive,
                digest,
                approved,
                "--apply-retire-sin-archivo",
            )
        )
        == 0
    )
    assert all(not path.exists() for path in paths)
    rows = p7_common.load_jsonl_index(archive / "index.jsonl")
    assert len(rows) == 1
    assert [entry["status"] for entry in rows[0]["entries"]] == [
        "RETIRADA",
        "RETIRADA",
    ]


@pytest.mark.parametrize("apply_flag", ["--apply-retire-sin-archivo", "--apply-retire"])
def test_retire_rejects_hanging_gitfile_without_side_effects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    apply_flag: str,
) -> None:
    origin, archive, _entries, digest, approved, paths = _sin_archivo_fixture(tmp_path)
    archive.mkdir()
    if apply_flag == "--apply-retire":
        assert (
            p7_retire.main(
                _sin_archivo_args(origin, archive, digest, approved, "--apply-archive")
            )
            == 0
        )
    assert _rmtree_robust(origin / ".git")
    (origin / ".git").write_text("gitdir: missing-worktree", encoding="utf-8")
    rows_before = p7_common.load_jsonl_index(archive / "index.jsonl")

    args = (
        _sin_archivo_args(origin, archive, digest, approved, apply_flag)
        if apply_flag == "--apply-retire-sin-archivo"
        else _args(origin, archive, digest, approved, apply_flag)
    )
    assert p7_retire.main(args) == 1
    assert all(path.exists() for path in paths)
    assert p7_common.load_jsonl_index(archive / "index.jsonl") == rows_before


def test_retire_sin_archivo_rejects_repo_without_head_without_side_effects(
    tmp_path: Path,
) -> None:
    origin, archive, _entries, digest, approved, paths = _sin_archivo_fixture(tmp_path)
    _git(origin, "add", paths[0].name)
    (origin / ".git" / "HEAD").unlink()
    archive.mkdir()

    assert (
        p7_retire.main(
            _sin_archivo_args(
                origin,
                archive,
                digest,
                approved,
                "--apply-retire-sin-archivo",
            )
        )
        == 1
    )
    assert all(path.exists() for path in paths)
    assert not (archive / "index.jsonl").exists()


def test_retire_dry_run_and_apply_report_same_hanging_gitfile_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    origin, archive, _entries, digest, approved, _paths = _sin_archivo_fixture(tmp_path)
    archive.mkdir()
    assert _rmtree_robust(origin / ".git")
    (origin / ".git").write_text("gitdir: missing-worktree", encoding="utf-8")

    apply_rc, _apply_out, apply_err = _capture_main(
        capsys,
        _sin_archivo_args(
            origin,
            archive,
            digest,
            approved,
            "--apply-retire-sin-archivo",
        ),
    )
    dry_rc, _dry_out, dry_err = _capture_main(
        capsys,
        _sin_archivo_args(
            origin,
            archive,
            digest,
            approved,
            "--json",
        ),
    )

    assert apply_rc == dry_rc == 1
    assert apply_err == dry_err
    assert apply_err.startswith("ERROR: ")
    assert str(origin / ".git") in apply_err


@pytest.mark.parametrize("apply_flag", ["--apply-retire-sin-archivo", "--apply-retire"])
@pytest.mark.parametrize("git_failure", ["dubious", "missing"])
def test_retire_git_failures_abort_without_side_effects(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    apply_flag: str,
    git_failure: str,
) -> None:
    origin, archive, _entries, digest, approved, paths = _sin_archivo_fixture(tmp_path)
    archive.mkdir()
    rows_before: list[dict[str, object]] = []
    if apply_flag == "--apply-retire":
        assert (
            p7_retire.main(_args(origin, archive, digest, approved, "--apply-archive"))
            == 0
        )
        rows_before = p7_common.load_jsonl_index(archive / "index.jsonl")
    if git_failure == "dubious":
        monkeypatch.setattr(
            p7_common,
            "_git",
            lambda *_args, **_kwargs: subprocess.CompletedProcess(
                [], 1, stdout="", stderr="fatal: detected dubious ownership"
            ),
        )
    else:
        monkeypatch.setattr(p7_common.shutil, "which", lambda _name: None)

    args = (
        _sin_archivo_args(origin, archive, digest, approved, apply_flag)
        if apply_flag == "--apply-retire-sin-archivo"
        else _args(origin, archive, digest, approved, apply_flag)
    )
    rc, out, err = _capture_main(capsys, args)
    assert rc == 1
    assert out == ""
    assert err.startswith("ERROR: ")
    assert all(path.exists() for path in paths)
    rows_path = archive / "index.jsonl"
    rows = p7_common.load_jsonl_index(rows_path)
    assert rows == rows_before


@pytest.mark.parametrize("failure", ["git", "sha256", "procedencia"])
def test_retire_sin_archivo_dry_run_and_apply_share_preconditions(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    origin, archive, entries, digest, approved, paths = _sin_archivo_fixture(tmp_path)
    archive.mkdir()
    if failure == "git":
        monkeypatch.setattr(
            p7_common,
            "_git",
            lambda *_args, **_kwargs: subprocess.CompletedProcess(
                [], 1, stdout="", stderr="fatal: detected dubious ownership"
            ),
        )
    elif failure == "sha256":
        entries[0]["sha256"] = "0" * 64
        digest = _write_list(approved, entries)
    else:
        entries[0]["procedencia"] = str(tmp_path / "missing-provenance")
        digest = _write_list(approved, entries)

    dry_args = _sin_archivo_args(origin, archive, digest, approved, "--json")
    dry_rc, _dry_out, dry_err = _capture_main(capsys, dry_args)
    apply_args = _sin_archivo_args(
        origin, archive, digest, approved, "--apply-retire-sin-archivo"
    )
    apply_rc, _apply_out, apply_err = _capture_main(capsys, apply_args)
    assert dry_rc == apply_rc == 1
    assert dry_err == apply_err
    assert all(path.exists() for path in paths)
    assert not (archive / "index.jsonl").exists()


def test_retire_sin_archivo_dry_run_reports_predicted_statuses(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    origin, archive, _entries, digest, approved, paths = _sin_archivo_fixture(tmp_path)
    _git(origin, "config", "user.email", "test@example.com")
    _git(origin, "config", "user.name", "test")
    _git(origin, "add", paths[0].name)
    _git(origin, "commit", "-q", "-m", "fixture")
    archive.mkdir()

    dry_rc, dry_out, dry_err = _capture_main(
        capsys, _sin_archivo_args(origin, archive, digest, approved, "--json")
    )
    assert dry_rc == 0, dry_err
    predicted = json.loads(dry_out)["candidates"]
    assert [entry["estado_previsto"] for entry in predicted] == [
        "SALTADA_VERSIONADA",
        "RETIRADA",
    ]
    assert all("estado_previsto" not in entry for entry in _entries)

    assert (
        p7_retire.main(
            _sin_archivo_args(
                origin,
                archive,
                digest,
                approved,
                "--apply-retire-sin-archivo",
            )
        )
        == 0
    )
    rows = p7_common.load_jsonl_index(archive / "index.jsonl")
    assert [entry["status"] for entry in rows[0]["entries"]] == [
        "SALTADA_VERSIONADA",
        "RETIRADA",
    ]


def test_apply_archive_and_retire_allow_non_git_origin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    origin, archive, _entry, digest, approved = _fixture(tmp_path)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    # The archive fixture is a git repository; remove its metadata so both
    # archive and retire exercise the tolerated non-repository case.
    import shutil

    shutil.rmtree(origin / ".git")
    archive.mkdir()
    assert (
        p7_retire.main(_args(origin, archive, digest, approved, "--apply-archive")) == 0
    )
    assert (
        p7_retire.main(_args(origin, archive, digest, approved, "--apply-retire")) == 0
    )
    assert not (origin / "old.md").exists()
    rows = p7_common.load_jsonl_index(archive / "index.jsonl")
    assert rows[-1]["removed"][0]["status"] == "RETIRADA"


def test_retire_sin_archivo_salta_versionados_con_el_mismo_criterio(
    tmp_path: Path,
) -> None:
    origin, archive, _entries, digest, approved, paths = _sin_archivo_fixture(tmp_path)
    _git(origin, "config", "user.email", "test@example.com")
    _git(origin, "config", "user.name", "test")
    _git(origin, "add", paths[0].name)
    _git(origin, "commit", "-q", "-m", "fixture")
    archive.mkdir()
    assert (
        p7_retire.main(
            _sin_archivo_args(
                origin,
                archive,
                digest,
                approved,
                "--apply-retire-sin-archivo",
            )
        )
        == 0
    )
    assert paths[0].exists()
    assert not paths[1].exists()
    rows = p7_common.load_jsonl_index(archive / "index.jsonl")
    assert [item["status"] for item in rows[0]["entries"]] == [
        "SALTADA_VERSIONADA",
        "RETIRADA",
    ]


@pytest.mark.parametrize("defect", ["procedencia", "ticket", "missing", "same"])
def test_retire_sin_archivo_rechaza_procedencia_y_ticket_sin_borrar(
    tmp_path: Path, defect: str
) -> None:
    origin, archive, entries, _digest, approved, paths = _sin_archivo_fixture(tmp_path)
    broken = dict(entries[0])
    if defect == "procedencia":
        del broken["procedencia"]
    elif defect == "ticket":
        del broken["ticket"]
    elif defect == "missing":
        broken["procedencia"] = str((tmp_path / "missing-base").resolve())
    else:
        broken["procedencia"] = str(paths[0].resolve())
    entries[0] = broken
    digest = _write_list(approved, entries)
    archive.mkdir()
    assert (
        p7_retire.main(
            _sin_archivo_args(
                origin,
                archive,
                digest,
                approved,
                "--apply-retire-sin-archivo",
            )
        )
        == 1
    )
    assert all(path.exists() for path in paths)


@pytest.mark.parametrize("change", ["size", "mtime", "sha256", "list-sha256"])
def test_retire_sin_archivo_recomprueba_todo_antes_de_borrar(
    tmp_path: Path, change: str
) -> None:
    origin, archive, _entries, digest, approved, paths = _sin_archivo_fixture(tmp_path)
    if change == "size":
        paths[0].write_bytes(paths[0].read_bytes() + b"!")
    elif change == "mtime":
        stamp = paths[0].stat().st_mtime + 30
        os.utime(paths[0], (stamp, stamp))
    elif change == "sha256":
        paths[0].write_bytes(b"changed a")
    else:
        digest = "0" * 64
    archive.mkdir()
    assert (
        p7_retire.main(
            _sin_archivo_args(
                origin,
                archive,
                digest,
                approved,
                "--apply-retire-sin-archivo",
            )
        )
        == 1
    )
    assert all(path.exists() for path in paths)


def test_retire_sin_archivo_fichero_abierto_aborta_sin_borrar(
    tmp_path: Path,
) -> None:
    if os.name != "nt":
        pytest.skip("la sonda de fichero abierto usa Windows real")
    origin, archive, _entries, digest, approved, paths = _sin_archivo_fixture(tmp_path)
    # Bloquea la ULTIMA entrada, no la primera: si la sonda de fichero abierto
    # se omitiera, el borrado procesaria paths[0] con exito antes de topar con
    # el bloqueo en paths[-1], dejando un borrado parcial que SI delataria al
    # mutante (en vez de depender, por casualidad de orden, del propio
    # os.unlink nativo fallando ya en la primera entrada).
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            (
                "import ctypes, sys; "
                "h=ctypes.windll.kernel32.CreateFileW(sys.argv[1], 0x80000000, "
                "1, None, 3, 0x80, None); "
                "assert h != -1; print('READY', flush=True); input(); "
                "ctypes.windll.kernel32.CloseHandle(h)"
            ),
            str(paths[-1]),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "READY"
        archive.mkdir()
        assert (
            p7_retire.main(
                _sin_archivo_args(
                    origin,
                    archive,
                    digest,
                    approved,
                    "--apply-retire-sin-archivo",
                )
            )
            == 1
        )
        assert all(path.exists() for path in paths)
    finally:
        if holder.stdin is not None:
            holder.stdin.write("\n")
            holder.stdin.flush()
        holder.wait(timeout=10)


def test_retire_sin_archivo_dry_run_por_defecto_valida_y_lista(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    origin, archive, _entries, digest, approved, paths = _sin_archivo_fixture(tmp_path)
    archive.mkdir()
    assert p7_retire.main(_sin_archivo_args(origin, archive, digest, approved)) == 0
    assert all(path.exists() for path in paths)
    assert not (archive / "index.jsonl").exists()
    output = capsys.readouterr().out
    assert "derived-a.txt" in output
    assert "derived-b.txt" in output


def test_retire_sin_archivo_sin_lista_aprobada_aborta(tmp_path: Path) -> None:
    origin, archive, _entries, digest, approved, paths = _sin_archivo_fixture(tmp_path)
    archive.mkdir()
    approved.unlink()
    assert (
        p7_retire.main(
            _sin_archivo_args(
                origin,
                archive,
                digest,
                approved,
                "--apply-retire-sin-archivo",
            )
        )
        == 1
    )
    assert all(path.exists() for path in paths)


def test_indice_ignora_fila_retirado_sin_archivo(tmp_path: Path) -> None:
    archive = tmp_path / "archive"
    archive.mkdir()
    index = archive / "index.jsonl"
    p7_common.write_jsonl_index_atomic(
        index,
        [
            {
                "status": "RETIRADO_SIN_ARCHIVO",
                "family": "arranques",
                "list_sha256": "a" * 64,
                "entries": [],
            }
        ],
    )
    assert p7_retire._check_shared_index(archive, "arranques", index) is None


def test_recomprobacion_entrada(tmp_path: Path) -> None:
    origin, archive, _, digest, approved = _fixture(tmp_path)
    archive.mkdir()
    assert (
        p7_retire.main(_args(origin, archive, digest, approved, "--apply-archive")) == 0
    )
    source = origin / "old.md"
    stamp = source.stat().st_mtime + 30
    os.utime(source, (stamp, stamp))
    assert (
        p7_retire.main(_args(origin, archive, digest, approved, "--apply-retire")) == 1
    )
    assert source.exists()


def test_aborto_discrepancia(tmp_path: Path) -> None:
    origin, archive, _, digest, approved = _fixture(tmp_path)
    archive.mkdir()
    assert (
        p7_retire.main(_args(origin, archive, digest, approved, "--apply-archive")) == 0
    )
    source = origin / "old.md"
    source.write_text("changed", encoding="utf-8")
    assert (
        p7_retire.main(_args(origin, archive, digest, approved, "--apply-retire")) == 1
    )
    assert source.exists()


def test_registro_externo(tmp_path: Path) -> None:
    origin, archive, _, digest, approved = _fixture(tmp_path)
    archive.mkdir()
    assert (
        p7_retire.main(_args(origin, archive, digest, approved, "--apply-archive")) == 0
    )
    assert (archive / "index.jsonl").is_file()
    assert not (origin / "index.jsonl").exists()


def test_dry_run_por_defecto(tmp_path: Path) -> None:
    origin, archive, _, digest, approved = _fixture(tmp_path)
    archive.mkdir()
    assert p7_retire.main(_args(origin, archive, digest, approved)) == 0
    assert list(archive.rglob("*.zip")) == []
    assert not (archive / "index.jsonl").exists()
    assert not list(archive.rglob("*.manifest.json"))


def test_aplicacion_solo_via_p7(tmp_path: Path) -> None:
    origin, archive, _, digest, approved = _fixture(tmp_path)
    archive.mkdir()

    def boom(*_args: object, **_kwargs: object) -> None:
        raise p7_common.ArchiveError("sentinel P7")

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(p7_common, "verify_list_entries", boom)
    assert (
        p7_retire.main(_args(origin, archive, digest, approved, "--apply-archive")) == 1
    )
    assert list(archive.rglob("*.zip")) == []
    monkeypatch.undo()
    assert (
        p7_retire.main(_args(origin, archive, digest, approved, "--apply-archive")) == 0
    )
    assert origin.joinpath("old.md").exists()
    assert len(list(archive.rglob("*.zip"))) == 1


def test_fallo_disco_D(tmp_path: Path) -> None:  # noqa: N802
    origin, _, _, digest, approved = _fixture(tmp_path)
    archive = tmp_path / "absent" / "flight_archive"
    assert p7_retire.main(_args(origin, archive, digest, approved)) == 4
    assert not archive.exists()


def test_no_junctions(tmp_path: Path) -> None:
    if os.name != "nt":
        pytest.skip("junction requiere Windows")
    origin, archive, _, _digest, approved = _fixture(tmp_path)
    target = tmp_path / "target"
    target.mkdir()
    (target / "inside.md").write_text("inside", encoding="utf-8")
    junction = origin / "link.md"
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
        normal = origin / "normal.md"
        normal.write_text("normal", encoding="utf-8")
        approved_entry = {
            "rel": "normal.md",
            "size": normal.stat().st_size,
            "mtime": normal.stat().st_mtime,
            "sha256": p7_common.sha256_file(normal),
        }
        approved.write_text(json.dumps(approved_entry) + "\n", encoding="utf-8")
        good_hash = hashlib.sha256(approved.read_bytes()).hexdigest()
        walked_manifest = p7_common.manifest_of_tree(origin)
        assert all("inside.md" not in row["rel"] for row in walked_manifest)
        archive.mkdir()
        assert (
            p7_retire.main(
                _args(origin, archive, good_hash, approved, "--apply-archive")
            )
            == 0
        )
        manifest = json.loads(
            next(archive.rglob("*.manifest.json")).read_text(encoding="utf-8")
        )
        assert all(not row["rel"].startswith("link.md/") for row in manifest)
        inside = target / "inside.md"
        nested_entry = {
            "rel": "link.md/inside.md",
            "size": inside.stat().st_size,
            "mtime": inside.stat().st_mtime,
            "sha256": p7_common.sha256_file(inside),
        }
        approved.write_text(json.dumps(nested_entry) + "\n", encoding="utf-8")
        nested_hash = hashlib.sha256(approved.read_bytes()).hexdigest()
        nested_archive = tmp_path / "archive_nested"
        nested_archive.mkdir()
        assert (
            p7_retire.main(
                _args(
                    origin,
                    nested_archive,
                    nested_hash,
                    approved,
                    "--apply-archive",
                )
            )
            == 1
        )
        assert not list(nested_archive.rglob("*.zip"))
    finally:
        subprocess.run(
            ["cmd", "/c", "rmdir", str(junction)],
            check=False,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )


def test_no_toca_versionados(tmp_path: Path) -> None:
    origin, archive, _, digest, approved = _fixture(tmp_path, commit=True)
    archive.mkdir()
    assert (
        p7_retire.main(_args(origin, archive, digest, approved, "--apply-archive")) == 0
    )
    assert (
        p7_retire.main(_args(origin, archive, digest, approved, "--apply-retire")) == 0
    )
    assert (origin / "old.md").exists()
    rows = p7_common.load_jsonl_index(archive / "index.jsonl")
    assert rows[-1]["removed"][0]["status"] == "SALTADA_VERSIONADA"


def test_no_toca_versionados_ignora_mayusculas_en_rutas(tmp_path: Path) -> None:
    probe = tmp_path / "A_probe"
    probe.write_text("probe", encoding="utf-8")
    if not (tmp_path / "a_probe").exists():
        probe.unlink()
        pytest.skip("filesystem sensible a mayusculas")
    probe.unlink()
    origin, archive, entry, digest, approved = _fixture(tmp_path, commit=True)
    entry["rel"] = "OLD.MD"
    approved.write_text(json.dumps(entry, sort_keys=True) + "\n", encoding="utf-8")
    digest = hashlib.sha256(approved.read_bytes()).hexdigest()
    archive.mkdir()

    assert (
        p7_retire.main(_args(origin, archive, digest, approved, "--apply-archive")) == 0
    )
    manifest_path = next(archive.rglob("*.manifest.json"))
    assert len(json.loads(manifest_path.read_text(encoding="utf-8"))) == 1
    assert (
        p7_retire.main(_args(origin, archive, digest, approved, "--apply-retire")) == 0
    )
    assert (origin / "old.md").exists()
    rows = p7_common.load_jsonl_index(archive / "index.jsonl")
    assert rows[-1]["removed"][0]["status"] == "SALTADA_VERSIONADA"


def test_apply_archive_no_deja_zip_huerfano_si_falla_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    origin, archive, _, digest, approved = _fixture(tmp_path)
    archive.mkdir()

    def fail_manifest(_origin: Path) -> list[dict[str, object]]:
        raise p7_common.ArchiveError("fallo inyectado")

    monkeypatch.setattr(p7_common, "manifest_of_tree", fail_manifest)
    assert (
        p7_retire.main(_args(origin, archive, digest, approved, "--apply-archive")) != 0
    )
    family = archive / "arranques"
    assert list(family.glob("*.zip")) == []
    assert list(family.glob("*.manifest.json")) == []
    assert list(family.glob(".*")) == []
    assert p7_common.load_jsonl_index(archive / "index.jsonl") == []

    monkeypatch.undo()
    assert (
        p7_retire.main(_args(origin, archive, digest, approved, "--apply-archive")) == 0
    )
    assert len(list(family.glob("*.zip"))) == 1
    assert len(p7_common.load_jsonl_index(archive / "index.jsonl")) == 1
    assert p7_retire.main(_args(origin, archive, digest, approved)) == 0


def test_apply_retire_rechaza_manifesto_heterogeneo_tamperado(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    origin, archive, _, digest, approved = _fixture(tmp_path)
    archive.mkdir()
    assert (
        p7_retire.main(_args(origin, archive, digest, approved, "--apply-archive")) == 0
    )
    manifest_path = next(archive.rglob("*.manifest.json"))
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    tampered = dict(manifest[0])
    tampered["extra"] = 1
    manifest.append(tampered)
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    assert (
        p7_retire.main(_args(origin, archive, digest, approved, "--apply-retire")) == 1
    )
    assert origin.joinpath("old.md").exists()
    assert "manifiesto" in capsys.readouterr().err


def test_apply_archive_rechaza_manifesto_heterogeneo_y_revierte(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    origin, archive, entry, digest, approved = _fixture(tmp_path)
    archive.mkdir()

    class MissingSha256(dict[str, object]):
        def __getitem__(self, key: str) -> object:
            if key == "sha256":
                return entry["sha256"]
            return super().__getitem__(key)

    heterogeneous = MissingSha256(
        {
            "rel": entry["rel"],
            "size": entry["size"],
            "mtime": entry["mtime"],
        }
    )
    monkeypatch.setattr(
        p7_common,
        "manifest_of_tree",
        lambda _origin: [dict(entry), heterogeneous],
    )
    assert (
        p7_retire.main(_args(origin, archive, digest, approved, "--apply-archive")) != 0
    )
    family = archive / "arranques"
    assert list(family.glob("*.zip")) == []
    assert list(family.glob("*.manifest.json")) == []
    assert p7_common.load_jsonl_index(archive / "index.jsonl") == []


def test_origin_reparse_point_rechazado_antes_de_escribir(tmp_path: Path) -> None:
    if os.name != "nt":
        pytest.skip("junction requiere Windows")
    _origin, archive, _, digest, approved = _fixture(tmp_path)
    target = tmp_path / "target"
    target.mkdir()
    (target / "old.md").write_text("old bytes", encoding="utf-8")
    junction = tmp_path / "origin-junction"
    result = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(junction), str(target)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if result.returncode != 0:
        pytest.fail(result.stderr or result.stdout)
    try:
        archive.mkdir()
        assert (
            p7_retire.main(
                _args(junction, archive, digest, approved, "--apply-archive")
            )
            == 2
        )
        assert not (archive / ".p7.lock").exists()
        assert not (archive / "index.jsonl").exists()
        assert list(archive.rglob("*.zip")) == []
        assert (target / "old.md").exists()
    finally:
        subprocess.run(
            ["cmd", "/c", "rmdir", str(junction)],
            check=False,
            encoding="utf-8",
            errors="replace",
        )


@pytest.mark.parametrize("rel", ["C:evil.txt", "\\\\evil.txt"])
def test_rutas_enraizadas_o_de_unidad_rechazadas(tmp_path: Path, rel: str) -> None:
    origin, archive, entry, _digest, approved = _fixture(tmp_path)
    entry["rel"] = rel
    approved.write_text(json.dumps(entry, sort_keys=True) + "\n", encoding="utf-8")
    digest = hashlib.sha256(approved.read_bytes()).hexdigest()
    archive.mkdir()
    assert (
        p7_retire.main(_args(origin, archive, digest, approved, "--apply-archive")) != 0
    )
    assert not (archive / ".p7.lock").exists()
    assert not list(archive.rglob("*.zip"))
    assert (origin / "old.md").exists()


def test_cuadre_bidireccional(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    origin, archive, _, digest, approved = _fixture(tmp_path)
    archive.mkdir()
    assert (
        p7_retire.main(_args(origin, archive, digest, approved, "--apply-archive")) == 0
    )
    index = archive / "index.jsonl"
    saved = p7_common.load_jsonl_index(index)
    p7_common.write_jsonl_index_atomic(index, [])
    assert p7_retire.main(_args(origin, archive, digest, approved)) == 1
    assert "fichero_sin_fila" in capsys.readouterr().err
    missing = dict(saved[0])
    missing["zip"] = str(archive / "arranques" / "missing.zip")
    missing["manifest"] = str(archive / "arranques" / "missing.manifest.json")
    p7_common.write_jsonl_index_atomic(index, [missing])
    assert p7_retire.main(_args(origin, archive, digest, approved)) == 1
    assert "fila_sin_fichero" in capsys.readouterr().err


def test_ttl_solo_genera_candidatas(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    origin, archive, entry, digest, approved = _fixture(tmp_path)
    archive.mkdir()
    old = time.time() - 30 * 86400
    os.utime(origin / "old.md", (old, old))
    entry["mtime"] = old
    approved.write_text(json.dumps(entry, sort_keys=True) + "\n", encoding="utf-8")
    digest = hashlib.sha256(approved.read_bytes()).hexdigest()
    before = origin.joinpath("old.md").read_bytes()
    result = p7_retire.main(
        _args(origin, archive, digest, approved, "--ttl-dias", "7", "--json")
    )
    output = capsys.readouterr().out
    assert result == 0
    assert '"rel": "old.md"' in output
    assert origin.joinpath("old.md").read_bytes() == before
    assert not list(archive.rglob("*.zip"))
    assert not (archive / "index.jsonl").exists()
    assert p7_common.classify_candidates(
        [entry], now=entry["mtime"] + 86401, ttl_dias=1, min_age_segundos=0
    ) == [entry]


def test_apply_archive_zip_manifest_and_rehash(tmp_path: Path) -> None:
    origin, archive, _, digest, approved = _fixture(tmp_path)
    archive.mkdir()
    assert (
        p7_retire.main(_args(origin, archive, digest, approved, "--apply-archive")) == 0
    )
    zip_path = next(archive.rglob("*.zip"))
    assert zipfile.ZipFile(zip_path).testzip() is None
    manifest_path = next(archive.rglob("*.manifest.json"))
    assert (
        p7_common.sha256_file(zip_path)
        == p7_common.load_jsonl_index(archive / "index.jsonl")[0]["zip_sha256"]
    )
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert all(set(row) == {"rel", "size", "mtime", "sha256"} for row in manifest)
    assert all(
        row["sha256"] == p7_common.sha256_file(origin / row["rel"]) for row in manifest
    )


def test_apply_retire_solo_despues_de_archivado(tmp_path: Path) -> None:
    origin, archive, _, digest, approved = _fixture(tmp_path)
    archive.mkdir()
    assert (
        p7_retire.main(_args(origin, archive, digest, approved, "--apply-retire")) == 1
    )
    assert (origin / "old.md").exists()
    assert (
        p7_retire.main(_args(origin, archive, digest, approved, "--apply-archive")) == 0
    )
    assert (
        p7_retire.main(_args(origin, archive, digest, approved, "--apply-retire")) == 0
    )
    assert not (origin / "old.md").exists()


@pytest.mark.skipif(
    sys.platform != "win32", reason="Requires the Windows process probe."
)
def test_apply_retire_aborta_con_proceso_vivo_en_origin(
    tmp_path: Path, lista_real: None
) -> None:
    """Before: an archived origin has a live child whose cwd is inside it.
    During: wait for the production probe, then attempt retirement.
    After: retirement fails and the source plus ledger remain unchanged.
    """
    origin, archive, _, digest, approved = _fixture(tmp_path)
    archive.mkdir()
    assert (
        p7_retire.main(_args(origin, archive, digest, approved, "--apply-archive")) == 0
    )
    child = subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.read()"],
        cwd=origin,
        stdin=subprocess.PIPE,
    )
    try:
        _process_probe.wait_until_processes_visible(
            probe=lambda: archive_tree.active_processes(origin),
            read_rows=archive_tree._process_rows,
            children=[child],
            clock=time.perf_counter,
            pause=lambda: time.sleep(0.1),
        )
        assert (
            p7_retire.main(_args(origin, archive, digest, approved, "--apply-retire"))
            != 0
        )
        assert (origin / "old.md").exists()
        rows = p7_common.load_jsonl_index(archive / "index.jsonl")
        assert all(row.get("status") != "RETIRADO" for row in rows)
    finally:
        child.terminate()
        child.wait(timeout=10)
        child.stdin.close()


def test_apply_retire_falla_cerrado_si_la_sonda_de_procesos_falla(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before: an archive is ready and the process probe is unavailable.
    During: make the production process-row probe raise its archive error.
    After: retirement fails closed without deleting the source or ledger row.
    """
    origin, archive, _, digest, approved = _fixture(tmp_path)
    archive.mkdir()
    assert (
        p7_retire.main(_args(origin, archive, digest, approved, "--apply-archive")) == 0
    )

    def fail_probe() -> list[tuple[int, str, str | None, int | None]]:
        raise archive_tree.ArchiveTreeError("cannot list processes")

    monkeypatch.setattr(archive_tree, "_process_rows", fail_probe)
    assert (
        p7_retire.main(_args(origin, archive, digest, approved, "--apply-retire")) != 0
    )
    assert (origin / "old.md").exists()
    rows = p7_common.load_jsonl_index(archive / "index.jsonl")
    assert all(row.get("status") != "RETIRADO" for row in rows)


def test_apply_retire_sin_proceso_vivo_retira_rc0(
    tmp_path: Path, lista_real: None
) -> None:
    """Before: an archived origin has no live process reference.
    During: run the normal apply-retire transition.
    After: the source is removed and the final ledger row is RETIRADO.
    """
    origin, archive, _, digest, approved = _fixture(tmp_path)
    archive.mkdir()
    assert (
        p7_retire.main(_args(origin, archive, digest, approved, "--apply-archive")) == 0
    )
    assert (
        p7_retire.main(_args(origin, archive, digest, approved, "--apply-retire")) == 0
    )
    assert not (origin / "old.md").exists()
    rows = p7_common.load_jsonl_index(archive / "index.jsonl")
    assert rows[-1]["status"] == "RETIRADO"


@pytest.mark.skipif(
    sys.platform != "win32", reason="Requires the Windows process probe."
)
def test_caracterizacion_limite_l1_sin_handles(
    tmp_path: Path, lista_real: None
) -> None:
    """Before: a child outside origin holds an open write handle into origin.
    During: synchronize on stdout and inspect the production process probe.
    After: the child is absent, documenting that L-1 does not enumerate handles.
    """
    origin, _archive, _entry, _digest, _approved = _fixture(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    target = origin / "old.md"
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys; p=sys.stdin.readline().strip(); f=open(p, 'a'); print('ready', flush=True); sys.stdin.read()",
        ],
        cwd=outside,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdin is not None
        assert child.stdout is not None
        child.stdin.write(str(target) + "\n")
        child.stdin.flush()
        assert child.stdout.readline().strip() == "ready"
        assert child.pid not in {
            pid for pid, _ in archive_tree.active_processes(origin)
        }
        assert child.poll() is None, "l-02 L-1: el hijo murio antes de acabar de mirar"
    finally:
        child.terminate()
        child.wait(timeout=10)
        child.stdin.close()
        child.stdout.close()


def test_reconciliacion_compartida_por_familia_y_precondicion(tmp_path: Path) -> None:
    origin_a, archive, _, digest_a, approved_a = _fixture(tmp_path / "a")
    origin_b, _, _, digest_b, approved_b = _fixture(tmp_path / "b")
    archive.mkdir()
    assert (
        p7_retire.main(
            _args_family(
                origin_a, archive, digest_a, approved_a, "a", "--apply-archive"
            )
        )
        == 0
    )
    assert (
        p7_retire.main(
            _args_family(
                origin_b, archive, digest_b, approved_b, "b", "--apply-archive"
            )
        )
        == 0
    )
    rows = p7_common.load_jsonl_index(archive / "index.jsonl")
    assert {row["family"] for row in rows} == {"a", "b"}
    assert (
        p7_retire.main(_args_family(origin_a, archive, digest_a, approved_a, "a")) == 0
    )
    assert (
        p7_retire.main(_args_family(origin_b, archive, digest_b, approved_b, "b")) == 0
    )

    broken = dict(rows[0])
    broken["family"] = "b"
    broken["zip"] = str(archive / "b" / "missing.zip")
    broken["manifest"] = str(archive / "b" / "missing.manifest.json")
    p7_common.write_jsonl_index_atomic(archive / "index.jsonl", [*rows, broken])
    before_zips = sorted((archive / "a").glob("*.zip"))
    assert (
        p7_retire.main(
            _args_family(
                origin_a, archive, digest_a, approved_a, "a", "--apply-archive"
            )
        )
        != 0
    )
    assert sorted((archive / "a").glob("*.zip")) == before_zips


@pytest.mark.parametrize("layout", ["archive_inside", "origin_inside", "equal"])
def test_archive_root_y_origin_no_se_superponen(
    tmp_path: Path, layout: str, capsys: pytest.CaptureFixture[str]
) -> None:
    origin, archive, _, digest, approved = _fixture(tmp_path / "fixture")
    if layout == "archive_inside":
        archive = origin / "archive"
        archive.mkdir()
    elif layout == "origin_inside":
        archive = tmp_path / "outer"
        archive.mkdir()
        origin = archive / "origin"
        origin.mkdir()
        source = origin / "old.md"
        source.write_text("old bytes", encoding="utf-8")
    else:
        archive = origin
    result = p7_retire.main(_args(origin, archive, digest, approved, "--apply-archive"))
    assert result == 2
    assert "archive-root" in capsys.readouterr().err
    assert not (archive / ".p7.lock").exists()
    assert not (archive / "index.jsonl").exists()
    assert list(archive.rglob("*.zip")) == []


def test_main_respeta_lock_vivo_y_corrupto(tmp_path: Path) -> None:
    origin, archive, _, digest, approved = _fixture(tmp_path / "live")
    archive.mkdir()
    lock = archive / ".p7.lock"
    lock.write_text(
        json.dumps({"pid": os.getpid(), "cwd": str(tmp_path)}), encoding="utf-8"
    )
    assert (
        p7_retire.main(_args(origin, archive, digest, approved, "--apply-archive")) != 0
    )
    assert lock.read_text(encoding="utf-8")
    assert not list(archive.rglob("*.zip"))
    assert not (archive / "index.jsonl").exists()

    origin, archive, _, digest, approved = _fixture(tmp_path / "corrupt")
    archive.mkdir()
    lock = archive / ".p7.lock"
    lock.write_bytes(b"not json")
    assert (
        p7_retire.main(_args(origin, archive, digest, approved, "--apply-archive")) != 0
    )
    assert lock.read_bytes() == b"not json"
    assert not list(archive.rglob("*.zip"))
    assert not (archive / "index.jsonl").exists()


def test_markdown_index_conserva_eol_de_plataforma(tmp_path: Path) -> None:
    """Before: an approved P7 list and an existing archive root under tmp_path.
    During: run the real apply-archive path that writes archive/INDEX.md.
    After: the markdown INDEX has content and the platform EOL semantics hold.
    """
    origin, archive, _, digest, approved = _fixture(tmp_path)
    archive.mkdir()
    assert (
        p7_retire.main(_args(origin, archive, digest, approved, "--apply-archive")) == 0
    )
    raw = (archive / "INDEX.md").read_bytes()
    assert raw.count(b"\n") > 0
    if os.linesep == "\r\n":
        assert raw.count(b"\r\n") == raw.count(b"\n")
    else:
        assert b"\r\n" not in raw
