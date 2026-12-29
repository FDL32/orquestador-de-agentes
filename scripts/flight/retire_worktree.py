"""Fail-closed, reversible retirement of settled T3 and extra-root worktrees.

Before: a motor repository, its T3 worktree root and a read-only T3 state
    database are available; the command is dry-run unless ``--apply`` is given.
During: enumerate linked T3 worktrees and declared extra-root children,
    evaluate c1-c5, publish verified evidence, re-check T3 after the staging
    move, and remove only unchanged non-versioned entries.
After: dry-run changes nothing; an applied retirement leaves a ZIP, manifest,
    JSONL record and a reproducible branch/SHA restoration command, or a named
    CONSERVADO/PARCIAL record.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
import zlib
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any


MOTOR_ROOT = Path(__file__).resolve().parents[2]
if str(MOTOR_ROOT) not in sys.path:
    sys.path.insert(0, str(MOTOR_ROOT))

from scripts.flight import archive_tree, p7_common  # noqa: E402


ALLOWED_PREFIXES = ("implantador-", "triaje-", "t3-")
MAX_ARCHIVE_BYTES = 200 * 1024 * 1024
# False: basta con que el trabajo este integrado en el HEAD del motor (c4).
# True: en una raiz extra, ademas, sus commits tienen que estar en origin/main.
EXIGE_PUBLICADO = False
PAUSA_HORAS = 24
FIRMES = ("--branches", "--tags", "--remotes", "--glob=refs/retired/*")
ACTIVE_STATUSES = {"running", "starting", "queued", "pending", "active", "started"}
TERMINAL_TASK_STATUSES = {"completed", "cancelled", "canceled", "disabled", "failed"}
REGISTRY_UNREADABLE = "c2: registro de sesiones no legible"
APPLY_NEEDS_FLIGHTS = "--sweep --apply exige --flights-root; no se retira nada"
LIST_NOT_APPROVED = "la lista no es la aprobada; no se retira nada"
PAUSED_NOT_CHECKED = "AVISO: sin --flights-root no se miran las sesiones en pausa"
TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:auth|token|tokens|credential|credentials)(?![A-Za-z0-9])", re.I
)
REGENERABLE_ROOTS = (
    ".venv",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
)


class RetirementError(RuntimeError):
    """A fail-closed retirement precondition or evidence operation failed."""


@dataclass(frozen=True)
class Worktree:
    """A linked worktree row parsed from Git's porcelain output."""

    path: Path
    head: str
    branch: str | None
    detached: bool


@dataclass(frozen=True)
class T3Decision:
    """Read-only ownership verdict with no message content."""

    ok: bool
    reason: str
    thread_ids: tuple[str, ...] = ()
    oldest_settled: float | None = None


def _canonical(path: Path | str) -> str:
    """Before: ``path`` may use different separators or case.
    During: resolve it without requiring the final path to exist.
    After: return the comparison key used on both Git and T3 sides.
    """
    try:
        return os.path.normcase(os.path.realpath(os.fspath(path)))
    except (OSError, TypeError):
        return os.path.normcase(os.path.abspath(os.fspath(path)))


def _run_git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Before: ``root`` is a Git checkout and args are fixed Git arguments.
    During: run Git with captured text output and no shell.
    After: return the real process result for explicit fail-closed handling.
    """
    try:
        return subprocess.run(  # noqa: S603
            ["git", "-C", str(root), *args],  # noqa: S607
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except OSError as exc:
        raise RetirementError(f"git no ejecutable: {exc}") from exc


def _git_output(root: Path, *args: str) -> str:
    """Before: Git command is expected to succeed.
    During: execute it through :func:`_run_git`.
    After: return stripped stdout or raise with stderr and rc.
    """
    result = _run_git(root, *args)
    if result.returncode:
        raise RetirementError(
            f"git {' '.join(args)} fallo rc={result.returncode}: {result.stderr.strip()}"
        )
    return result.stdout.strip()


def parse_worktree_porcelain(text: str) -> list[Worktree]:
    """Before: ``text`` is Git's ``worktree list --porcelain`` output.
    During: parse path, HEAD, optional branch and detached markers only.
    After: return deterministic linked-worktree rows without inspecting files.
    """
    rows: list[Worktree] = []
    current: dict[str, Any] = {}
    for raw in [*text.splitlines(), ""]:
        line = raw.rstrip("\r")
        if not line:
            if current.get("path") and current.get("head"):
                rows.append(
                    Worktree(
                        Path(str(current["path"])),
                        str(current["head"]),
                        current.get("branch"),
                        bool(current.get("detached")),
                    )
                )
            current = {}
            continue
        key, _, value = line.partition(" ")
        if key == "worktree":
            current["path"] = value
        elif key == "HEAD":
            current["head"] = value
        elif key == "branch":
            current["branch"] = value.removeprefix("refs/heads/")
        elif key == "detached":
            current["detached"] = True
    return rows


def list_worktrees(motor_root: Path) -> list[Worktree]:
    """Before: ``motor_root`` is the authoritative Git checkout.
    During: ask Git for linked worktrees in porcelain mode.
    After: return parsed rows or fail closed when Git cannot enumerate them.
    """
    return parse_worktree_porcelain(
        _git_output(motor_root, "worktree", "list", "--porcelain")
    )


def current_row(candidate: Worktree) -> Worktree:
    """Before: ``candidate`` came from a listing that may be minutes old.
    During: ask only that tree for its HEAD, its branch and whether Git still
        registers it at this path, never for every tree.
    After: return its current row, or fail closed when Git cannot tell, the tree
        is registered elsewhere or its branch is no longer the listed one.
    """
    head = _git_output(candidate.path, "rev-parse", "HEAD")
    ref = _run_git(candidate.path, "symbolic-ref", "-q", "HEAD")
    if ref.returncode not in (0, 1):
        raise RetirementError(f"rama no medible: {ref.stderr.strip()}")
    branch = ref.stdout.strip().removeprefix("refs/heads/") or None
    admin = Path(_git_output(candidate.path, "rev-parse", "--absolute-git-dir"))
    try:
        registered = (admin / "gitdir").read_text(encoding="utf-8").strip()
    except (OSError, ValueError) as exc:
        raise RetirementError(f"registro de Git no legible: {admin}") from exc
    if _canonical(Path(registered)) != _canonical(candidate.path / ".git"):
        raise RetirementError("Git ya no lo registra en esta ruta")
    if branch != candidate.branch:
        raise RetirementError("la rama ha cambiado durante la pasada")
    return Worktree(candidate.path, head, branch, branch is None)


def read_approved_list(path: Path, sha12: str) -> list[dict[str, str]]:
    """Before: ``path`` is the JSONL list a person approved and ``sha12`` its hash.
    During: compare the hash before parsing, then require path, branch and SHA.
    After: return its rows in order, or fail closed without a partial list.
    """
    try:
        raw = path.read_bytes()
        if not sha12 or hashlib.sha256(raw).hexdigest()[:12] != sha12:
            raise RetirementError(LIST_NOT_APPROVED)
        rows = [json.loads(line) for line in raw.decode("utf-8").splitlines() if line]
        for row in rows:
            if not all(isinstance(row[key], str) for key in ("ruta", "rama", "sha")):
                raise TypeError("list row")
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise RetirementError(f"lista aprobada no legible: {path}") from exc
    if not rows:
        raise RetirementError(f"lista aprobada vacia: {path}")
    return rows


def _approved_candidates(
    candidates: Iterable[Worktree], approved: Iterable[dict[str, str]]
) -> tuple[list[Worktree], dict[str, dict[str, str]]]:
    """Before: ``candidates`` is the pass listing and ``approved`` the read list.
    During: keep only listed trees, in list order, and name the ones not registered.
    After: return the selection and the approved rows by canonical path.
    """
    linked = {_canonical(row.path): row for row in candidates}
    expected = {_canonical(row["ruta"]): row for row in approved}
    for key, row in expected.items():
        if key not in linked:
            print(f"NO REGISTRADO {row['ruta']}: esta en la lista y Git no lo conoce")
    return [linked[key] for key in expected if key in linked], expected


def check_scope(
    candidate: Worktree,
    *,
    t3_root: Path,
    linked_rows: Iterable[Worktree] | None = None,
    extra_roots: Iterable[Path] = (),
) -> tuple[bool, str]:
    """Before: ``candidate`` is a Git worktree row and roots are explicit.
    During: apply extra-root branch rules first, otherwise enforce the T3 name,
        containment and linked-row identity rules.
    After: return an actionable c1 verdict without changing state.
    """
    extra_key = _extra_root_key(
        candidate.path, t3_root=t3_root, extra_roots=extra_roots
    )
    if extra_key is not None:
        return _check_extra_scope(candidate, linked_rows)
    name = candidate.path.name.lower()
    if not any(name.startswith(prefix) for prefix in ALLOWED_PREFIXES):
        return False, "c1: prefijo de worktree no permitido"
    root_key = _canonical(t3_root)
    path_key = _canonical(candidate.path)
    if path_key == root_key or not path_key.startswith(root_key + os.sep):
        return False, "c1: worktree fuera de la raiz T3"
    if linked_rows is not None and not any(
        _canonical(row.path) == path_key for row in linked_rows
    ):
        return False, "c1: worktree no figura enlazado en Git"
    return True, "c1: conforme"


def _parse_timestamp(value: object) -> float | None:
    """Before: ``value`` is a T3 timestamp or null.
    During: parse ISO-8601 UTC and numeric epoch forms without guessing local time.
    After: return UTC epoch seconds, or ``None`` for invalid/missing values.
    """
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str):
        return None
    raw = value.strip()
    try:
        parsed = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.timestamp()


def _table_columns(connection: sqlite3.Connection, table: str) -> set[str]:
    """Before: ``table`` came from SQLite's own table-name query.
    During: inspect only schema metadata through PRAGMA.
    After: return lowercase column names, or raise on an unusable schema.
    """
    try:
        rows = connection.execute(
            f'PRAGMA table_info("{table.replace(chr(34), chr(34) * 2)}")'
        )
    except sqlite3.DatabaseError as exc:
        raise RetirementError(f"esquema T3 ilegible: {table}") from exc
    columns = {str(row[1]).lower() for row in rows.fetchall()}
    if not columns:
        raise RetirementError(f"tabla T3 vacia o ausente: {table}")
    return columns


def _table_names(connection: sqlite3.Connection) -> set[str]:
    """Before: a read-only SQLite connection is open.
    During: query SQLite metadata, never message payloads.
    After: return the available table names.
    """
    try:
        return {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
    except sqlite3.DatabaseError as exc:
        raise RetirementError(f"base T3 ilegible: {exc}") from exc


def _active_value(status: object) -> bool:
    """Before: ``status`` is a run/subagent/task status value.
    During: normalize the finite active-state vocabulary.
    After: return whether the owner remains active.
    """
    return str(status or "").strip().lower() in ACTIVE_STATUSES


def read_t3_owners(  # noqa: C901
    db_path: Path, worktree_path: Path, *, now: float | None = None
) -> T3Decision:
    """Before: ``db_path`` names the T3 state store and no write is allowed.
    During: open SQLite with ``mode=ro``, read only ownership/status columns,
        parse ``payload_json`` fields and apply the two-hour/reopen rules.
    After: return a c2 verdict without exposing or reading message content.
    """
    now = time.time() if now is None else float(now)
    db_path = Path(db_path).expanduser().resolve()
    if not db_path.is_file():
        return T3Decision(False, "c2: base T3 ausente o ilegible")
    uri = f"file:{db_path.as_posix()}?mode=ro"
    try:
        connection = sqlite3.connect(uri, uri=True)
    except sqlite3.Error as exc:
        return T3Decision(False, f"c2: base T3 ilegible: {exc}")
    try:
        names = _table_names(connection)
        thread_table = "orchestration_v2_projection_threads"
        run_table = "orchestration_v2_projection_runs"
        task_table = "scheduled_tasks"
        if not {thread_table, run_table, task_table} <= names:
            missing = sorted({thread_table, run_table, task_table} - names)
            return T3Decision(
                False, f"c2: esquema T3 distinto; faltan {','.join(missing)}"
            )
        thread_columns = _table_columns(connection, thread_table)
        run_columns = _table_columns(connection, run_table)
        task_columns = _table_columns(connection, task_table)
        if not {"thread_id", "payload_json"} <= thread_columns:
            return T3Decision(
                False, "c2: esquema de threads sin thread_id/payload_json"
            )
        if not {"thread_id", "status"} <= run_columns:
            return T3Decision(False, "c2: esquema de runs sin thread_id/status")
        if "thread_id" not in task_columns:
            return T3Decision(False, "c2: esquema de scheduled_tasks sin thread_id")
        target = _canonical(worktree_path)
        matched: list[tuple[str, dict[str, Any]]] = []
        for thread_id, raw_payload in connection.execute(
            f'SELECT thread_id, payload_json FROM "{thread_table}"'  # noqa: S608
        ).fetchall():
            try:
                payload = json.loads(raw_payload or "{}")
            except (TypeError, ValueError, json.JSONDecodeError):
                return T3Decision(False, "c2: payload_json de thread ilegible")
            if not isinstance(payload, dict):
                return T3Decision(False, "c2: payload_json de thread no es objeto")
            value = payload.get("worktreePath")
            if value and _canonical(str(value)) == target:
                matched.append((str(thread_id), payload))
        if not matched:
            return T3Decision(False, "c2: sin hilo dueño del worktree")
        oldest: float | None = None
        for _thread_id, payload in matched:
            settled = _parse_timestamp(payload.get("settledAt"))
            unsettled = _parse_timestamp(payload.get("unsettledAt"))
            override = payload.get("settledOverride")
            if override not in (None, "settled"):
                return T3Decision(False, "c2: hilo reabierto por settledOverride")
            if settled is None:
                return T3Decision(False, "c2: hilo sin settledAt")
            if unsettled is not None and unsettled > settled:
                return T3Decision(False, "c2: hilo reabierto por unsettledAt")
            if now - settled <= 2 * 3600:
                return T3Decision(False, "c2: hilo asentado hace menos de 2 horas")
            oldest = settled if oldest is None else min(oldest, settled)
        thread_ids = tuple(item[0] for item in matched)
        placeholders = ",".join("?" for _ in thread_ids)
        rows = connection.execute(
            f'SELECT thread_id, status FROM "{run_table}" WHERE thread_id IN ({placeholders})',  # noqa: S608
            thread_ids,
        ).fetchall()
        if any(_active_value(row[1]) for row in rows):
            return T3Decision(False, "c2: run activo del worktree", thread_ids, oldest)
        subagent_tables = {
            name
            for name in names
            if "subagent" in name.lower() or "sub_agent" in name.lower()
        }
        for table in sorted(subagent_tables):
            columns = _table_columns(connection, table)
            if not {"thread_id", "status"} <= columns:
                return T3Decision(False, f"c2: esquema de subagentes invalido: {table}")
            rows = connection.execute(
                f'SELECT thread_id, status FROM "{table}" WHERE thread_id IN ({placeholders})',  # noqa: S608
                thread_ids,
            ).fetchall()
            if any(_active_value(row[1]) for row in rows):
                return T3Decision(
                    False, "c2: subagente vivo del worktree", thread_ids, oldest
                )
        task_select = "thread_id"
        if "enabled" in task_columns:
            task_select += ", enabled"
        if "status" in task_columns:
            task_select += ", status"
        for row in connection.execute(
            f'SELECT {task_select} FROM "{task_table}" WHERE thread_id IN ({placeholders})',  # noqa: S608
            thread_ids,
        ).fetchall():
            values = list(row)[1:]
            enabled = True if "enabled" not in task_columns else bool(values.pop(0))
            status = values[0] if values else None
            if enabled and (
                status is None or str(status).lower() not in TERMINAL_TASK_STATUSES
            ):
                return T3Decision(
                    False,
                    "c2: tarea programada activa del worktree",
                    thread_ids,
                    oldest,
                )
        return T3Decision(True, "c2: conforme", thread_ids, oldest)
    except (sqlite3.Error, OSError, RetirementError) as exc:
        return T3Decision(False, f"c2: base T3 no verificable: {exc}")
    finally:
        connection.close()


def _pid_running(pid: object) -> bool:
    """Before: ``pid`` is an untrusted lock owner value.
    During: use the same live-PID semantics as the shared P7 helper.
    After: return false only for an invalid/dead PID, never raise.
    """
    try:
        value = int(pid)
    except (TypeError, ValueError):
        return False
    if value <= 0:
        return False
    try:
        return bool(p7_common._pid_alive(value))
    except (AttributeError, OSError, ValueError, TypeError):
        return False


def _live_lock_for_worktree(path: Path, lock: Path) -> bool:
    """Before: ``lock`` may contain JSON lock metadata.
    During: require a live PID whose recorded cwd belongs to ``path``.
    After: return whether this lock blocks c3.
    """
    try:
        data = json.loads(lock.read_text(encoding="utf-8"))
        owner = data.get("cwd") or data.get("worktree")
        owner_key = _canonical(owner) if owner else ""
        path_key = _canonical(path)
        belongs = bool(owner_key == path_key or owner_key.startswith(path_key + os.sep))
        return belongs and _pid_running(data.get("pid"))
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return False


def check_activity(candidate: Path, motor_root: Path) -> tuple[bool, str]:
    """Before: ``candidate`` is a linked worktree under review.
    During: inspect Git operation markers, live pytest locks and archive-tree
        process detection without mutating any marker or lock.
    After: return c3's fail-closed verdict and reason.
    """
    git_dir_text = _git_output(candidate, "rev-parse", "--git-dir")
    git_dir = Path(git_dir_text)
    if not git_dir.is_absolute():
        git_dir = candidate / git_dir
    for marker in ("index.lock", "MERGE_HEAD", "REBASE_HEAD", "CHERRY_PICK_HEAD"):
        if (git_dir / marker).exists():
            return False, f"c3: marca Git activa {marker}"
    lock_candidates = [
        candidate / ".agent" / "runtime" / "pytest-safe" / "pytest.lock",
        candidate / ".agent" / "runtime" / "pytest-safe" / "pytest-canonical.lock",
        motor_root / ".agent" / "runtime" / "pytest-safe" / "pytest.lock",
        motor_root / ".agent" / "runtime" / "pytest-safe" / "pytest-canonical.lock",
        git_dir / "agent-runtime" / "pytest-canonical.lock",
        git_dir / "agent-runtime" / "relevo_suite.mutex",
    ]
    if any(
        lock.is_file() and _live_lock_for_worktree(candidate, lock)
        for lock in lock_candidates
    ):
        return False, "c3: lock pytest vivo del worktree"
    try:
        processes = archive_tree.active_processes(candidate)
    except (OSError, archive_tree.ArchiveTreeError) as exc:
        return False, f"c3: procesos no verificables: {exc}"
    if processes:
        return False, "c3: proceso vivo con cwd o comando dentro del worktree"
    return True, "c3: conforme"


def _status_entries(root: Path) -> list[tuple[str, str]]:
    """Before: ``root`` is a cleanly discoverable Git worktree.
    During: read porcelain status with ignored and individual untracked entries.
    After: return status code and path pairs without modifying Git.
    """
    output = _git_output(root, "status", "--porcelain=v1", "-uall", "--ignored")
    entries = []
    for line in output.splitlines():
        if len(line) < 3:
            continue
        entries.append((line[:2], line[3:].strip().strip('"')))
    return entries


def _local_branch_contains(root: Path, head: str) -> bool:
    """Before: ``head`` is a resolved Git commit SHA.
    During: ask local refs whether they contain the detached commit.
    After: return true only for a local branch containment result.
    """
    result = _run_git(
        root, "for-each-ref", "--contains", head, "--format=%(refname)", "refs/heads"
    )
    return result.returncode == 0 and bool(result.stdout.strip())


def _live_suite(motor_root: Path) -> str | None:
    """Before: ``motor_root`` is the checkout that runs the pass.
    During: look at its own pytest lock and at the canonical one, which all its
        trees share under Git's common folder; a focal run elsewhere does not count.
    After: return where a suite is alive, or ``None``; a lock of a dead process, or
        older than a day, never waits.
    """
    own = motor_root / ".agent" / "runtime" / "pytest-safe" / "pytest.lock"
    common = _git_output(
        motor_root, "rev-parse", "--path-format=absolute", "--git-common-dir"
    )
    shared = Path(common) / "agent-runtime" / "pytest-canonical.lock"
    for lock in (own, shared):
        try:
            data = json.loads(lock.read_text(encoding="utf-8"))
            recent = time.time() - lock.stat().st_mtime < PAUSA_HORAS * 3600
            focal = lock == shared and data.get("mode") == "focal"
            if recent and not focal and _pid_running(data.get("pid")):
                return f"suite en marcha en {data.get('cwd')}"
        except (OSError, ValueError, AttributeError):  # noqa: PERF203
            continue
    return None


def must_wait(
    archive_root: Path, motor_root: Path, flights_root: Path | None, *, first: bool
) -> str | None:
    """Before: the pass may start, or continue with its next tree.
    During: look at the PARAR file (valid 24 hours since written), at live suites
        and at queue entries already at the integration gate.
    After: return why it has to wait, or ``None``; unreadable entries do not wait
        and an expired PARAR is mentioned only on the ``first`` look.
    """
    stop = archive_root / "PARAR"
    if stop.is_file():
        hours = (time.time() - stop.stat().st_mtime) / 3600
        if hours < PAUSA_HORAS:
            return f"PARAR desde hace {hours:.1f} h"
        if first:
            print(f"AVISO: PARAR caducado ({hours:.0f} h); se sigue")
    if suite := _live_suite(motor_root):
        return suite
    entries = () if flights_root is None else flights_root.glob("*/cola_pytest/*.json")
    for entry in entries:
        try:
            if json.loads(entry.read_text(encoding="utf-8"))["estado"] == "en_puerta":
                return f"puerta en marcha ({entry.stem})"
        except (OSError, ValueError, KeyError, TypeError):  # noqa: PERF203
            continue
    return None


def half_done(archive_root: Path) -> list[str]:
    """Before: the lifecycle index may hold retirements cut by a crash.
    During: keep the last row of each tree and look for its staged folder.
    After: return the trees that need a person; nothing is changed.
    """
    index = archive_root / "index.jsonl"
    if not index.is_file():
        return []
    last = {str(r.get("worktree")): r for r in p7_common.load_jsonl_index(index)}
    found = []
    for tree, row in last.items():
        path = Path(tree)
        staged = path.with_name(path.name + ".retiring")
        if row.get("status") in {"EN CURSO", "PARCIAL"} and staged.exists():
            found.append(tree)
    return found


def anchor_orphans(root: Path, name: str) -> list[str]:
    """Before: ``root`` is the tree about to be retired.
    During: anchor under ``refs/retired`` every commit that only its reflog or
        ORIG_HEAD still names, newest first, so ancestors need no ref.
    After: return the refs created, or raise before any deletion.
    """
    git_dir = Path(_git_output(root, "rev-parse", "--absolute-git-dir"))
    shas: list[str] = []
    for source in (git_dir / "logs" / "HEAD", git_dir / "ORIG_HEAD"):
        if source.is_file():
            text = source.read_text(encoding="utf-8", errors="replace")
            for line in reversed(text.splitlines()):
                shas += re.findall(r"[0-9a-f]{40}", line[:81])
    refs = []
    for sha in dict.fromkeys(shas):
        if _run_git(root, "cat-file", "-e", sha + "^{commit}").returncode:
            continue
        if _git_output(root, "rev-list", "-1", sha, "--not", *FIRMES):
            refs.append(_retired_ref(root, name, sha))
    return refs


def save_git_state(
    root: Path, family_dir: Path
) -> tuple[list[str], list[dict[str, str]]]:
    """Before: ``family_dir`` is the new evidence folder of this retirement.
    During: copy the tree's own Git folder and zip every nested ``.git``, folder
        or file, without following links; the shared helper reads the zip back.
    After: return the nested ``.git`` entries, relative to ``root``, and the digest
        of each file kept, or raise.
    """
    git_dir = Path(_git_output(root, "rev-parse", "--absolute-git-dir"))
    skip = shutil.ignore_patterns("index", "*.lock")
    shutil.copytree(git_dir, family_dir / "gitdir", ignore=skip)
    nested: list[Path] = []
    for current, dirs, files in os.walk(root, onerror=_unreadable):
        here = Path(current)
        if here != root and ".git" in {*dirs, *files}:
            nested.append(here / ".git")
        dirs[:] = [
            d
            for d in dirs
            if d not in {".git", ".venv", "node_modules", "uv-cache"}
            and not p7_common.is_reparse_or_link(here / d)
        ]
    kept = [entry.relative_to(root).as_posix() for entry in nested]
    rows = _git_rows(root, kept)
    if rows:
        archive_tree.create_verified_zip(family_dir / "git_anidados.zip", root, rows)
    return kept, rows


def _unreadable(error: OSError) -> None:
    """Before: ``os.walk`` could not list a folder and would skip it in silence.
    During: turn the omission into the error it is.
    After: raise, so nothing is deleted without having been seen.
    """
    raise RetirementError(f"E2: carpeta ilegible: {error}") from error


def _git_files(entry: Path) -> list[Path]:
    """Before: ``entry`` is a nested ``.git``, folder or file.
    During: list its files; a link cannot be kept in the zip, so it is refused.
    After: return every file, or raise when there is a link or an unreadable folder.
    """
    found = [entry]
    folder = entry.is_dir() and not p7_common.is_reparse_or_link(entry)
    for current, dirs, files in os.walk(entry, onerror=_unreadable) if folder else ():
        found += [Path(current) / name for name in (*dirs, *files)]
    if links := [path for path in found if p7_common.is_reparse_or_link(path)]:
        raise RetirementError(f"E2: enlace en un .git de dentro: {links[0]}")
    return sorted(path for path in found if not path.is_dir())


def _git_rows(root: Path, nested: list[str]) -> list[dict[str, str]]:
    """Before: ``nested`` names ``.git`` entries relative to ``root``.
    During: digest every file inside them.
    After: return one row per file, comparable before and after moving the tree.
    """
    return [
        {
            "rel": path.relative_to(root).as_posix(),
            "sha256": p7_common.sha256_file(path),
        }
        for relative in nested
        for path in _git_files(root / relative)
    ]


def drop_nested_git(
    retiring: Path, nested: list[str], rows: list[dict[str, str]]
) -> None:
    """Before: the tree was moved and ``rows`` was zipped some time earlier.
    During: compare names and digests of all those ``.git`` with what was zipped,
        and only then delete them.
    After: none is left to stop ``git worktree remove``, or raise with all intact.
    """
    if _git_rows(retiring, nested) != rows:
        raise RetirementError("E1: un .git de dentro ha cambiado desde su copia")
    for relative in nested:
        _delete_target(retiring / relative)


def _retired_ref(root: Path, name: str, head: str) -> str:
    """Before: detached HEAD and a valid worktree name are available.
    During: create the next durable ``refs/retired`` anchor with Git.
    After: return the created ref name, or raise before any deletion.
    """
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", name)
    existing = _git_output(
        root, "for-each-ref", "--format=%(refname)", f"refs/retired/{safe}"
    )
    numbers = [
        int(item.rsplit("/", 1)[-1])
        for item in existing.splitlines()
        if item.rsplit("/", 1)[-1].isdigit()
    ]
    ref = f"refs/retired/{safe}/{max(numbers, default=0) + 1}"
    if _run_git(root, "update-ref", ref, head).returncode:
        raise RetirementError(f"c4: no se pudo anclar {ref}")
    return ref


def check_versioned_work(
    candidate: Worktree, *, allow_reflog_anchor: bool = True
) -> tuple[bool, str, str | None]:
    """Before: ``candidate`` is a linked Git worktree.
    During: check branch/detached reachability, tracked status and index flags.
    After: return c4 verdict, reason and an optional detached-anchor hint.
    """
    entries = _status_entries(candidate.path)
    tracked_dirty = [
        code for code, _ in entries if code not in {"??", "!!"} and code.strip()
    ]
    if tracked_dirty:
        if any(code.strip() == "A" for code in tracked_dirty):
            return False, "c4: fichero anadido en el indice", None
        return False, "c4: cambios versionados modificados/staged", None
    flags = _git_output(candidate.path, "ls-files", "-v").splitlines()
    if any(line[:1] in {"h", "S"} for line in flags):
        return False, "c4: assume-unchanged o skip-worktree activo", None
    if candidate.branch:
        return True, "c4: punta de rama local", None
    if _local_branch_contains(candidate.path, candidate.head):
        return True, "c4: detached contenido en rama local", None
    if allow_reflog_anchor:
        reflog = _run_git(candidate.path, "reflog", "show", "--format=%H", "HEAD")
        if reflog.returncode == 0 and candidate.head in reflog.stdout.splitlines():
            return True, "c4: detached con ancla de reflog pendiente", candidate.head
    return False, "c4: detached fuera de ramas locales", None


def _relative_key(path: Path, root: Path) -> str:
    """Before: ``path`` is inside ``root``.
    During: derive a portable slash-separated relative path.
    After: return the stable manifest/status key.
    """
    return path.relative_to(root).as_posix()


def _regenerable_root(relative: str) -> str | None:
    """Before: ``relative`` is a worktree-relative path.
    During: apply the c5 regenerable precedence before any forbidden-name test.
    After: return the removable root key or ``None``.
    """
    parts = relative.replace("\\", "/").split("/")
    lower = [part.lower() for part in parts]
    if any(part in REGENERABLE_ROOTS for part in lower):
        index = next(i for i, part in enumerate(lower) if part in REGENERABLE_ROOTS)
        return "/".join(parts[: index + 1])
    if (
        len(parts) >= 3
        and lower[0] == ".agent"
        and lower[1] == "runtime"
        and lower[2] == "uv-cache"
    ):
        return ".agent/runtime/uv-cache"
    if (
        len(parts) >= 2
        and lower[0] == ".opencode"
        and lower[1]
        in {"node_modules", "package.json", "package-lock.json", ".gitignore"}
    ):
        return "/".join(parts[:2])
    if any(part.lower().endswith(".egg-info") for part in parts):
        index = next(i for i, part in enumerate(lower) if part.endswith(".egg-info"))
        return "/".join(parts[: index + 1])
    return None


def _forbidden_path(relative: str) -> bool:
    """Before: ``relative`` is not regenerable under c5 precedence.
    During: match private/env and delimited auth/token/credential words.
    After: return true only for a literal prohibited archive path.
    """
    parts = relative.replace("\\", "/").split("/")
    for part in parts:
        lower = part.lower()
        if lower == "privada" or lower.startswith(".env") or TOKEN_RE.search(part):
            return True
    return False


def _iter_nonversioned(root: Path, tracked: set[str]) -> list[Path]:
    """Before: ``root`` is a worktree and ``tracked`` is Git's path set.
    During: walk without following links and omit Git metadata/tracked paths.
    After: return actual non-versioned files and links, deterministically.
    """
    found: list[Path] = []
    try:
        for current, dirs, files in os.walk(root, topdown=True, followlinks=False):
            current_path = Path(current)
            original_dirs = list(dirs)
            for name in original_dirs:
                path = current_path / name
                rel = _relative_key(path, root)
                if (
                    name != ".git"
                    and rel not in tracked
                    and p7_common.is_reparse_or_link(path)
                ):
                    found.append(path)
            dirs[:] = [
                name
                for name in original_dirs
                if name != ".git"
                and not p7_common.is_reparse_or_link(current_path / name)
            ]
            for name in files:
                if name == ".git":
                    continue
                path = current_path / name
                rel = _relative_key(path, root)
                if rel not in tracked:
                    found.append(path)
    except OSError as exc:
        raise RetirementError(f"c5: no se pudo listar no-versionados: {exc}") from exc
    return sorted(found, key=lambda item: _relative_key(item, root))


def _link_type(path: Path) -> str:
    """Before: ``path`` is a detected non-versioned link/reparse point.
    During: distinguish a symbolic link from a Windows junction without resolving it.
    After: return the manifest link type used by restoration evidence.
    """
    return "symlink" if path.is_symlink() else "junction"


def classify_unversioned(root: Path) -> dict[str, Any]:
    """Before: ``root`` is a Git worktree with no c1-c4 mutation underway.
    During: classify each non-versioned entry, with regenerable precedence and
        delimited forbidden-word matching; calculate the evidence byte total.
    After: return immutable-style rows and a fail-closed c5 verdict.
    """
    tracked = p7_common.git_tracked_files_or_empty_if_no_repo(root)
    paths = _iter_nonversioned(root, {item.replace("\\", "/") for item in tracked})
    rows: list[dict[str, Any]] = []
    selected_roots: set[str] = set()
    evidence_bytes = 0
    for path in paths:
        rel = _relative_key(path, root)
        regenerable = _regenerable_root(rel)
        if regenerable:
            if regenerable in selected_roots or any(
                rel.startswith(item + "/") for item in selected_roots
            ):
                continue
            selected_roots.add(regenerable)
            rows.append(
                {
                    "rel": regenerable,
                    "disposition": "regenerable",
                    "path": root / regenerable,
                }
            )
            continue
        if _forbidden_path(rel):
            rows.append({"rel": rel, "disposition": "forbidden", "path": path})
            continue
        if p7_common.is_reparse_or_link(path):
            try:
                target = os.readlink(path)
            except OSError as exc:
                raise RetirementError(f"c5: enlace ilegible: {rel}") from exc
            rows.append(
                {
                    "rel": rel,
                    "disposition": "evidence",
                    "link": True,
                    "link_type": _link_type(path),
                    "target": target,
                    "path": path,
                }
            )
            continue
        try:
            info = path.stat()
        except OSError as exc:
            raise RetirementError(f"c5: fichero ilegible: {rel}") from exc
        evidence_bytes += info.st_size
        rows.append({"rel": rel, "disposition": "evidence", "path": path})
    if any(row["disposition"] == "forbidden" for row in rows):
        return {
            "ok": False,
            "reason": "c5: fichero prohibido para archivar",
            "rows": rows,
            "evidence_bytes": evidence_bytes,
        }
    if evidence_bytes > MAX_ARCHIVE_BYTES:
        return {
            "ok": False,
            "reason": "c5: evidencia supera 200 MB",
            "rows": rows,
            "evidence_bytes": evidence_bytes,
        }
    return {
        "ok": True,
        "reason": "c5: conforme",
        "rows": rows,
        "evidence_bytes": evidence_bytes,
    }


def _manifest_for_rows(
    root: Path, rows: Iterable[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Before: c5 rows are classified and their paths are unchanged.
    During: reuse P7 link detection and SHA-256 metadata for every removable or
        evidentiary file, recording links without traversing their targets.
    After: return a deterministic manifest suitable for ZIP and deletion checks.
    """
    manifest: list[dict[str, Any]] = []
    for row in rows:
        path = Path(row["path"])
        rel = str(row["rel"])
        if row.get("link"):
            manifest.append(
                {
                    "rel": rel,
                    "link": True,
                    "link_type": row.get("link_type", "symlink"),
                    "target": row.get("target", ""),
                }
            )
            continue
        if path.is_dir():
            for child in p7_common.walk_files_no_links(path):
                info = child.stat()
                manifest.append(
                    {
                        "rel": _relative_key(child, root),
                        "size": info.st_size,
                        "mtime": info.st_mtime,
                        "sha256": p7_common.sha256_file(child),
                        "disposition": row["disposition"],
                    }
                )
        elif path.is_file() and not p7_common.is_reparse_or_link(path):
            info = path.stat()
            manifest.append(
                {
                    "rel": rel,
                    "size": info.st_size,
                    "mtime": info.st_mtime,
                    "sha256": p7_common.sha256_file(path),
                    "disposition": row["disposition"],
                }
            )
    return sorted(manifest, key=lambda item: item["rel"])


def _uncopied(retiring: Path, rows: Iterable[dict[str, Any]]) -> list[str]:
    """Before: the tree was just renamed and ``rows`` is what was listed to copy.
    During: list it again; what can be regenerated does not count.
    After: return the entries that nobody copied, so nothing is deleted yet.
    """
    listed = {str(row["rel"]) for row in rows}
    return [
        str(row["rel"])
        for row in classify_unversioned(retiring)["rows"]
        if row["disposition"] != "regenerable" and str(row["rel"]) not in listed
    ]


def _extended(path: Path) -> Path:
    """Before: ``path`` is a validated deletion target.
    During: add the Windows extended-length prefix only on Windows.
    After: return the OS-specific path used for deletion.
    """
    if os.name != "nt":
        return path
    absolute = str(path.resolve())
    return (
        Path("\\\\?\\" + absolute)
        if not absolute.startswith("\\\\?\\")
        else Path(absolute)
    )


def _unlink_file(target: Path) -> None:
    """Before: ``target`` is a regular file already copied or regenerable.
    During: when Windows refuses, clear the read-only mark Git puts on objects.
    After: the file is absent, or the second refusal is raised.
    """
    try:
        target.unlink()
    except PermissionError:
        target.chmod(stat.S_IWRITE)
        target.unlink()


def _delete_target(path: Path) -> None:  # noqa: C901
    """Before: ``path`` passed manifest identity and is not a link target.
    During: remove one file/link or a regenerable directory without following
        nested reparse points, using P7's link-safe file walker.
    After: the selected target is absent or an exception leaves it intact.
    """
    target = _extended(path)
    if p7_common.is_reparse_or_link(path):
        path.unlink()
        return
    if not path.is_dir():
        _unlink_file(target)
        return
    files = p7_common.walk_files_no_links(path)
    links: list[Path] = []
    directories: list[Path] = []
    for current, dirnames, filenames in os.walk(path, topdown=True, followlinks=False):
        current_path = Path(current)
        safe_dirs: list[str] = []
        for name in dirnames:
            entry = current_path / name
            if p7_common.is_reparse_or_link(entry):
                links.append(entry)
            else:
                safe_dirs.append(name)
                directories.append(entry)
        dirnames[:] = safe_dirs
        for name in filenames:
            entry = current_path / name
            if p7_common.is_reparse_or_link(entry):
                links.append(entry)
    for file_path in files:
        if p7_common.is_reparse_or_link(file_path):
            file_path.unlink()
        else:
            _unlink_file(_extended(file_path))
    for link in sorted(links, key=lambda item: len(item.parts), reverse=True):
        if link.exists() or link.is_symlink():
            link.unlink()
    for directory in sorted(
        directories, key=lambda item: len(item.parts), reverse=True
    ):
        if not p7_common.is_reparse_or_link(directory):
            directory.rmdir()
    path.rmdir()


def _remove_directory_if_empty(path: Path) -> None:
    """Before: ``path`` is a non-link directory after planned deletions.
    During: remove it only when empty, leaving tracked or unexpected contents
        untouched for the caller's fail-closed continuation.
    After: an empty directory is absent; a non-empty or inaccessible one stays.
    """
    try:
        path.rmdir()
    except OSError:
        return


def _same_manifest(root: Path, manifest: list[dict[str, Any]]) -> None:
    """Before: ``manifest`` is the pre-mutation snapshot.
    During: verify all regular files using the shared P7 verifier.
    After: return only when every file remains byte-identical.
    """
    p7_common.verify_manifest_entries(
        root,
        [row for row in manifest if not row.get("link")],
    )


def _atomic_json(path: Path, value: Any) -> None:
    """Before: ``value`` is JSON serializable and parent is local archive disk.
    During: write a UTF-8 temporary file and replace it atomically.
    After: ``path`` contains the complete JSON value.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    try:
        temporary.write_text(
            json.dumps(value, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        os.replace(temporary, path)
    except OSError as exc:
        temporary.unlink(missing_ok=True)
        raise RetirementError(f"no se pudo escribir evidencia {path}: {exc}") from exc


def _record(archive_root: Path, row: dict[str, Any]) -> None:
    """Before: ``row`` is a serializable lifecycle record.
    During: append it through P7's atomic JSONL index primitive.
    After: the archive register contains the new row.
    """
    index = archive_root / "index.jsonl"
    rows = p7_common.load_jsonl_index(index)
    rows.append(row)
    p7_common.write_jsonl_index_atomic(index, rows)


EXTRA_BRANCH_PREFIXES = ("implantador/", "triaje/", "t3/")


def _extra_root_key(
    path: Path, *, t3_root: Path, extra_roots: Iterable[Path]
) -> str | None:
    """Before: ``path`` and declared roots may use aliases or links.
    During: resolve the path, give T3 precedence, and match only a direct child
        against the canonical extra-root keys.
    After: return the matching extra-root key, or ``None`` for non-children.
    """
    path_key = _canonical(path)
    t3_key = _canonical(t3_root)
    if path_key == t3_key or path_key.startswith(t3_key + os.sep):
        return None
    parent_key = os.path.dirname(path_key)
    for root in extra_roots:
        root_key = _canonical(root)
        if parent_key == root_key:
            return root_key
    return None


def _check_extra_scope(
    candidate: Worktree, linked_rows: Iterable[Worktree] | None
) -> tuple[bool, str]:
    """Before: ``candidate`` is a direct child of a declared extra root.
    During: use the current linked row when available and validate its branch.
    After: return the fail-closed extra-root c1 verdict without mutations.
    """
    current = candidate
    if linked_rows is not None:
        candidate_key = _canonical(candidate.path)
        current = next(
            (row for row in linked_rows if _canonical(row.path) == candidate_key),
            None,
        )
        if current is None:
            return False, "c1: worktree no figura enlazado en Git"
    if not current.branch:
        return False, "c1: detached en raiz extra"
    if not current.branch.startswith(EXTRA_BRANCH_PREFIXES):
        return False, "c1: rama no permitida en raiz extra"
    return True, "c1: conforme"


def _outside_main(path: Path) -> str | None:
    """Before: ``path`` is an extra-root worktree with a linked branch.
    During: compare its real HEAD to the published main ref without fetching.
    After: return the exact c1 blocker, or ``None`` only for measurable clean
        and patch-equivalent history.
    """
    reference = "refs/remotes/origin/main"
    try:
        merges = _run_git(path, "rev-list", "--merges", "--count", f"{reference}..HEAD")
        if merges.returncode != 0:
            return "c1: commits fuera de main no medibles"
        merge_count = merges.stdout.strip()
        if not merge_count.isdecimal():
            return "c1: commits fuera de main no medibles"
        if int(merge_count) != 0:
            return f"c1: {merge_count} merges fuera de origin/main"
        cherry = _run_git(path, "cherry", reference, "HEAD")
        if cherry.returncode != 0:
            return "c1: commits fuera de main no medibles"
    except RetirementError:
        return "c1: commits fuera de main no medibles"
    pending = 0
    for line in cherry.stdout.splitlines():
        if line.startswith("+ "):
            pending += 1
        elif not line.startswith("- "):
            return "c1: commits fuera de main no medibles"
    if pending:
        return f"c1: {pending} commits fuera de origin/main"
    return None


def _select_candidates(  # noqa: C901
    candidates: Iterable[Worktree], *, t3_root: Path, extra_roots: Iterable[Path]
) -> list[Worktree]:
    """Before: ``candidates`` is Git's ordered linked-worktree list.
    During: group T3-compatible names and direct extra-root children, then
        interleave the groups in declaration order while removing duplicates.
    After: return the bounded-sweep input order without mutating Git state.
    """
    rows = list(candidates)
    extra_roots = tuple(extra_roots)
    roots: list[str] = []
    for root in extra_roots:
        key = _canonical(root)
        if key not in roots:
            roots.append(key)
    if not roots:
        return [
            candidate
            for candidate in rows
            if any(
                candidate.path.name.lower().startswith(prefix)
                for prefix in ALLOWED_PREFIXES
            )
        ]
    groups: dict[str, list[Worktree]] = {"": []}
    groups.update({key: [] for key in roots})
    seen: set[str] = set()
    for candidate in rows:
        candidate_key = _canonical(candidate.path)
        if candidate_key in seen:
            continue
        seen.add(candidate_key)
        extra_key = _extra_root_key(
            candidate.path, t3_root=t3_root, extra_roots=extra_roots
        )
        if extra_key is not None and extra_key in groups:
            groups[extra_key].append(candidate)
        elif any(
            candidate.path.name.lower().startswith(prefix)
            for prefix in ALLOWED_PREFIXES
        ):
            groups[""].append(candidate)
    selected: list[Worktree] = []
    indexes = {key: 0 for key in groups}
    ordered_keys = ["", *roots]
    while True:
        added = False
        for key in ordered_keys:
            index = indexes[key]
            group = groups[key]
            if index < len(group):
                selected.append(group[index])
                indexes[key] = index + 1
                added = True
        if not added:
            return selected


def restore_from_archive(record: dict[str, Any], destination: Path) -> None:
    """Before: ``record`` names a verified manifest/ZIP pair and destination.
    During: verify and extract evidence through ``archive_tree`` and recreate
        recorded links without following or deleting their targets.
    After: evidence and links are restored, or the operation fails closed.
    """
    try:
        payload = json.loads(Path(str(record["manifest"])).read_text(encoding="utf-8"))
        manifest = list(payload["files"])
        archive_tree.extract_verified_zip(
            Path(str(record["zip"])),
            Path(destination),
            [row for row in manifest if row.get("disposition") == "evidence"],
        )
        for row in manifest:
            if not row.get("link"):
                continue
            link = Path(destination) / str(row["rel"])
            link.parent.mkdir(parents=True, exist_ok=True)
            if link.exists() or link.is_symlink():
                _delete_target(link)
            if row.get("link_type") == "junction" and os.name == "nt":
                result = subprocess.run(  # noqa: S603
                    [  # noqa: S607
                        "cmd",
                        "/c",
                        "mklink",
                        "/J",
                        str(link),
                        str(row["target"]),
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if result.returncode:
                    raise RetirementError(
                        f"no se pudo recrear junction {link}: {result.stderr.strip()}"
                    )
            else:
                os.symlink(str(row["target"]), link)
    except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise RetirementError(f"restauracion no verificable: {exc}") from exc


def resume_partial(archive_root: Path, state_db: Path) -> dict[str, Any]:
    """Before: ``archive_root`` may contain a PARCIAL lifecycle row.
    During: re-consult c2 and restore evidence only when the owner remains safe.
    After: return a named restoration result; no partial row is silently deleted.
    """
    rows = p7_common.load_jsonl_index(Path(archive_root) / "index.jsonl")
    partial = next(
        (row for row in reversed(rows) if row.get("status") == "PARCIAL"), None
    )
    if partial is None:
        return {"status": "SIN_PARCIAL"}
    owner = read_t3_owners(state_db, Path(str(partial["worktree"])))
    destination = Path(str(partial["worktree"]))
    staging = destination.with_name(destination.name + ".retiring")
    target = staging if staging.exists() else destination
    if not owner.ok:
        restore_from_archive(partial, target)
        result = {
            **partial,
            "status": "RESTAURADO",
            "reason": f"E1: c2 ya no cumple; restaurado desde ZIP: {owner.reason}",
            "restored_to": str(target),
        }
        _record(Path(archive_root), result)
        return result
    restore_from_archive(partial, target)
    result = {**partial, "status": "RESTAURADO", "restored_to": str(target)}
    _record(Path(archive_root), result)
    return result


def _now_stamp(now: float | None = None) -> str:
    """Before: optional epoch is supplied for deterministic tests.
    During: format UTC with second precision.
    After: return a filesystem-safe timestamp.
    """
    value = dt.datetime.fromtimestamp(
        time.time() if now is None else now, dt.timezone.utc
    )
    return value.strftime("%Y%m%dT%H%M%SZ")


def _recreation_command(candidate: Worktree, zip_path: Path) -> str:
    """Before: candidate branch/HEAD and evidence ZIP are known.
    During: choose branch or detached SHA restoration syntax.
    After: return a shell-readable reconstruction command.
    """
    extract = f"powershell -NoProfile -Command \"Expand-Archive -LiteralPath '{zip_path}' -DestinationPath '{candidate.path}' -Force\""
    if candidate.branch:
        return f'git worktree add "{candidate.path}" "{candidate.branch}" && {extract}'
    return f'git worktree add --detach "{candidate.path}" {candidate.head} && {extract}'


def _archive_candidate(  # noqa: C901
    candidate: Worktree,
    *,
    motor_root: Path,
    archive_root: Path,
    state_db: Path,
    apply: bool,
    now: float | None = None,
    flights_root: Path | None = None,
) -> dict[str, Any]:
    """Before: c1-c5 passed and archive disk is available for this candidate.
    During: create evidence, stage with ``git worktree move``, re-consult T3,
        look again after moving the tree when ``flights_root`` is set using its
        original path, delete unchanged selected entries, and remove the staged
        worktree without ``--force`` or global prune; ``None`` means do not look.
    After: return a lifecycle row; any mutation failure is recorded as PARCIAL.
    """
    c5 = classify_unversioned(candidate.path)
    if not c5["ok"]:
        return {
            "status": "CONSERVADO",
            "worktree": str(candidate.path),
            "reason": c5["reason"],
            "age_hours": None,
        }
    rows = c5["rows"]
    manifest_rows = (
        rows if apply else [row for row in rows if row.get("disposition") == "evidence"]
    )
    manifest = _manifest_for_rows(candidate.path, manifest_rows)
    family = f"{candidate.path.name}_{_now_stamp(now)}"
    if not apply:
        return {
            "status": "DRY_RUN",
            "worktree": str(candidate.path),
            "head": candidate.head,
            "branch": candidate.branch,
            "reason": "c1-c5 conformes; no se escribio evidencia en dry-run",
            "would_archive": [
                row["rel"] for row in manifest if row.get("disposition") == "evidence"
            ],
        }
    family_dir = archive_root / family
    family_dir.mkdir(parents=True, exist_ok=False)
    zip_path = family_dir / f"{family}.zip"
    manifest_path = family_dir / f"{family}.manifest.json"
    manifest_payload = {
        "worktree": str(candidate.path),
        "head": candidate.head,
        "branch": candidate.branch,
        "files": manifest,
    }
    archive_tree.create_verified_zip(
        zip_path,
        candidate.path,
        [row for row in manifest if row.get("disposition") == "evidence"],
    )
    _atomic_json(manifest_path, manifest_payload)
    try:
        nested, git_rows = save_git_state(candidate.path, family_dir)
        retired_ref = None
        if candidate.detached:
            retired_ref = _retired_ref(motor_root, candidate.path.name, candidate.head)
        orphans = anchor_orphans(candidate.path, candidate.path.name)
    except (OSError, RuntimeError, ValueError, zlib.error) as exc:
        shutil.rmtree(family_dir, ignore_errors=True)
        return {
            "status": "CONSERVADO",
            "worktree": str(candidate.path),
            "reason": f"E2: sin copia de Git, no se toca: {exc}",
            "sin_copia": True,
        }
    record = {
        "status": "EN CURSO",
        "family": family,
        "worktree": str(candidate.path),
        "head": candidate.head,
        "branch": candidate.branch,
        "zip": str(zip_path),
        "manifest": str(manifest_path),
        "recreate": _recreation_command(candidate, zip_path),
        "recreate_links": [
            {"rel": row["rel"], "target": row.get("target", "")}
            for row in manifest
            if row.get("link")
        ],
        "retired_ref": retired_ref,
        "orphan_refs": orphans,
        "nested_git": nested,
        "started_at": dt.datetime.now(dt.timezone.utc).isoformat(),
    }
    _record(archive_root, record)
    retiring = candidate.path.with_name(candidate.path.name + ".retiring")
    moved = False
    try:
        moved_result = _run_git(
            motor_root, "worktree", "move", str(candidate.path), str(retiring)
        )
        if moved_result.returncode:
            raise RetirementError(
                f"E1: git worktree move fallo: {moved_result.stderr.strip()}"
            )
        moved = True
        renewed = read_t3_owners(state_db, candidate.path)
        blocked = None if renewed.ok else f"reconsulta T3 bloqueo: {renewed.reason}"
        if blocked is None and flights_root is not None:
            blocked = paused_session_reason(
                flights_root, candidate.path, renewed.thread_ids
            )
        if blocked is None and (late := _uncopied(retiring, rows)):
            blocked = f"ha aparecido {late[0]} despues de la copia"
        if blocked:
            back = _run_git(
                motor_root, "worktree", "move", str(retiring), str(candidate.path)
            )
            status = "CONSERVADO: reactivado" if back.returncode == 0 else "PARCIAL"
            reason = f"E1: {blocked}"
            _record(archive_root, {**record, "status": status, "reason": reason})
            return {**record, "status": status, "reason": reason}
        _same_manifest(retiring, manifest)
        drop_nested_git(retiring, nested, git_rows)
        for row in sorted(
            manifest, key=lambda item: len(str(item["rel"]).split("/")), reverse=True
        ):
            path = retiring / str(row["rel"])
            if row.get("link"):
                if path.exists() or path.is_symlink():
                    _delete_target(path)
            elif path.exists():
                _delete_target(path)
        for row in rows:
            if row.get("disposition") != "regenerable":
                continue
            path = retiring / str(row["rel"])
            if path.exists():
                _delete_target(path)
        directories: list[Path] = []
        for current, dirnames, _filenames in os.walk(
            retiring, topdown=True, followlinks=False
        ):
            current_path = Path(current)
            safe_dirs: list[str] = []
            for name in dirnames:
                directory = current_path / name
                if not p7_common.is_reparse_or_link(directory):
                    safe_dirs.append(name)
                    directories.append(directory)
            dirnames[:] = safe_dirs
        for directory in sorted(
            directories, key=lambda item: len(item.parts), reverse=True
        ):
            _remove_directory_if_empty(directory)
        removed = _run_git(motor_root, "worktree", "remove", str(retiring))
        if removed.returncode:
            raise RetirementError(
                f"E1: git worktree remove fallo: {removed.stderr.strip()}"
            )
        _record(
            archive_root,
            {
                **record,
                "status": "RETIRADO",
                "finished_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            },
        )
        return {**record, "status": "RETIRADO"}
    except (
        OSError,
        RetirementError,
        p7_common.ArchiveError,
        archive_tree.ArchiveTreeError,
    ) as exc:
        if moved and retiring.exists() and not candidate.path.exists():
            _record(archive_root, {**record, "status": "PARCIAL", "reason": str(exc)})
        else:
            _record(archive_root, {**record, "status": "PARCIAL", "reason": str(exc)})
        return {**record, "status": "PARCIAL", "reason": str(exc)}


def _unintegrated_reason(motor_root: Path, head: str) -> str | None:
    """Before: ``motor_root`` is the executing motor and ``head`` is a branch SHA.
    During: compare merge reachability and patch-equivalent commits from the motor HEAD.
    After: return a c4 reason when integration is pending or unverifiable, else ``None``.
    """
    try:
        merges = _run_git(
            motor_root, "rev-list", "--merges", "--count", f"HEAD..{head}"
        )
        if merges.returncode != 0:
            return "c4: integracion no medible"
        merge_count = merges.stdout.strip()
        if not merge_count.isdecimal():
            return "c4: integracion no medible"
        if int(merge_count) != 0:
            return f"c4: {merge_count} merges que la troncal no tiene"
        cherry = _run_git(motor_root, "cherry", "HEAD", head)
        if cherry.returncode != 0:
            return "c4: integracion no medible"
    except RetirementError:
        return "c4: integracion no medible"
    pending = 0
    for line in cherry.stdout.splitlines():
        if line.startswith("+ "):
            pending += 1
        elif not line.startswith("- "):
            return "c4: integracion no medible"
    if pending:
        return f"c4: {pending} commits sin integrar en la troncal"
    return None


def evaluate_candidate(  # noqa: C901
    candidate: Worktree,
    *,
    motor_root: Path,
    t3_root: Path,
    state_db: Path,
    now: float | None = None,
    extra_roots: Iterable[Path] = (),
    flights_root: Path | None = None,
    linked_rows: list[Worktree] | None = None,
) -> tuple[bool, str]:
    """Before: candidate is parsed from the motor's linked-worktree list;
        ``linked_rows`` holds at least its current row, or ``None`` to ask Git for a new listing.
    During: evaluate c1, c2, c3, c4 and c5 in order, including extra-root
        branch and published-main checks, look at paused sessions after c2 when
        ``flights_root`` is set, and make no mutations; ``None`` means do not look.
    After: return eligibility and the first named blocking reason.
    """
    linked = list_worktrees(motor_root) if linked_rows is None else linked_rows
    extra_key = _extra_root_key(
        candidate.path, t3_root=t3_root, extra_roots=extra_roots
    )
    ok, reason = check_scope(
        candidate,
        t3_root=t3_root,
        linked_rows=linked,
        extra_roots=extra_roots,
    )
    if not ok:
        return False, reason
    if extra_key is not None and _canonical(candidate.path) == _canonical(motor_root):
        return False, "c1: es el arbol desde el que corre el motor"
    c2 = read_t3_owners(state_db, candidate.path, now=now)
    if not c2.ok:
        return False, c2.reason
    if flights_root is not None:
        paused = paused_session_reason(flights_root, candidate.path, c2.thread_ids)
        if paused:
            return False, paused
    ok, reason = check_activity(candidate.path, motor_root)
    if not ok:
        return False, reason
    ok, reason, _ = check_versioned_work(candidate)
    if not ok:
        return False, reason
    current = next(
        (row for row in linked if _canonical(row.path) == _canonical(candidate.path)),
        None,
    )
    if (current and current.branch) or candidate.branch:
        current_head = current.head if current is not None else candidate.head
        unintegrated = _unintegrated_reason(motor_root, current_head)
        if unintegrated:
            return False, unintegrated
    if extra_key is not None and EXIGE_PUBLICADO:
        outside_main = _outside_main(candidate.path)
        if outside_main:
            return False, outside_main
    c5 = classify_unversioned(candidate.path)
    return bool(c5["ok"]), str(c5["reason"])


def _row_text(value: object) -> str | None:
    """Before: a registry value may be absent, malformed, or whitespace.
    During: accept only non-empty strings after trimming both ends.
    After: return normalized text or ``None`` for invalid/empty values.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip()


def read_flight_registries(flights_root: Path) -> list[dict[str, Any]]:
    """Before: ``flights_root`` is the root containing flight directories.
    During: read every sorted ``*/session_registry.json`` and validate its rows.
    After: return all session rows, or fail closed with the offending path.
    """
    paths = sorted(flights_root.glob("*/session_registry.json"))
    if not paths:
        raise RetirementError(f"{REGISTRY_UNREADABLE}: {flights_root}")
    rows: list[dict[str, Any]] = []
    for path in paths:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise TypeError("registry root")
            sessions = data["sessions"]
            if not isinstance(sessions, list):
                raise TypeError("sessions")
            for row in sessions:
                if not isinstance(row, dict) or not isinstance(row["status"], str):
                    raise TypeError("session row")
                rows.append(row)
        except (OSError, ValueError, TypeError, KeyError, RecursionError) as exc:  # noqa: PERF203
            raise RetirementError(f"{REGISTRY_UNREADABLE}: {path}") from exc
    return rows


def paused_session_reason(
    flights_root: Path, worktree: Path, thread_ids: Iterable[str]
) -> str | None:
    """Before: a candidate path and its current T3 owner threads are known.
    During: compare each readable paused registry row by canonical tree or owner.
    After: return the conservation reason, including malformed-registry reasons.
    """
    thread_ids = tuple(thread_ids)
    target = _canonical(worktree)
    try:
        rows = read_flight_registries(flights_root)
    except RetirementError as exc:
        return str(exc)
    except OSError:
        return f"{REGISTRY_UNREADABLE}: {flights_root}"
    for row in rows:
        if not row["status"].strip().casefold().startswith("pausada"):
            continue
        tree = _row_text(row.get("worktree"))
        thread = _row_text(row.get("threadId"))
        code = row.get("code")
        if tree is None and thread is None:
            return f"c2: pausada {code} sin arbol ni hilo"
        if tree is not None and _canonical(tree) == target:
            return f"c2: sesion en pausa {code}"
        if thread is not None and thread in thread_ids:
            return f"c2: sesion en pausa {code}"
    return None


def sweep(  # noqa: C901
    *,
    motor_root: Path,
    t3_root: Path,
    state_db: Path,
    archive_root: Path,
    apply: bool = False,
    maximum: int = 10,
    maximum_minutes: int = 40,
    now: float | None = None,
    stats: dict[str, Any] | None = None,
    extra_roots: Iterable[Path] = (),
    flights_root: Path | None = None,
    approved: list[dict[str, str]] | None = None,
) -> list[dict[str, Any]]:
    """Before: roots are explicit, ``approved`` is ``None`` or a read list, and both sweep limits are positive.
    During: hold one shared P7 lock, read the registries before the first tree
        when ``flights_root`` is set, interleave candidate groups by turns,
        evaluate candidates, and optionally retire no more than the configured
        attempts within the configured time; print conserved reasons and >24h
        warnings; ``None`` means do not look. Git lists every tree once per
        pass; each candidate is then refreshed alone.
    After: return one result per considered candidate and release the lock.
    """
    inicio = time.monotonic()
    extra_roots = tuple(extra_roots)
    if maximum <= 0:
        raise RetirementError("--max debe ser positivo")
    if maximum_minutes <= 0:
        raise RetirementError("--minutos-max debe ser positivo")
    candidates = list_worktrees(motor_root)
    expected: dict[str, dict[str, str]] = {}
    if approved is None:
        selected = _select_candidates(
            candidates, t3_root=t3_root, extra_roots=extra_roots
        )
    else:
        selected, expected = _approved_candidates(candidates, approved)
    selected = [t for t in selected if not t.path.name.endswith(".retiring")]
    if not archive_root.exists():
        print(f"CONSERVADO: archivo ausente {archive_root}")
        return [{"status": "CONSERVADO", "reason": "D: ausente; no se retira"}]
    lock = archive_root / ".p7.lock"
    p7_common.acquire_lock(lock, pid=os.getpid(), cwd=str(Path.cwd()))
    results: list[dict[str, Any]] = []
    attempts = 0
    corte: str | None = None
    try:
        if flights_root is not None:
            read_flight_registries(flights_root)
        broken = half_done(archive_root)
        cut = {_canonical(tree) for tree in broken}
        for tree in broken:
            print(f"A MEDIAS {tree}: su retirada se corto; hace falta una persona")
        for candidate in selected:
            if _canonical(candidate.path) in cut:
                continue
            if waiting := must_wait(
                archive_root, motor_root, flights_root, first=not results
            ):
                print(f"ESPERA: {waiting}")
                corte = "espera"
                break
            if attempts >= maximum:
                corte = "max"
                break
            if time.monotonic() - inicio >= maximum_minutes * 60:
                corte = "tiempo"
                break
            eligible, reason = True, ""
            try:
                candidate = current_row(candidate)
            except RetirementError as exc:
                eligible, reason = False, f"c1: {exc}"
            row = expected.get(_canonical(candidate.path))
            if (
                eligible
                and row is not None
                and (candidate.branch, candidate.head) != (row["rama"], row["sha"])
            ):
                eligible, reason = False, "ha cambiado desde la lista aprobada"
            if eligible:
                eligible, reason = evaluate_candidate(
                    candidate,
                    motor_root=motor_root,
                    t3_root=t3_root,
                    state_db=state_db,
                    now=now,
                    extra_roots=extra_roots,
                    flights_root=flights_root,
                    # Cada arbol ya fue refrescado; evaluar solo su propia fila evita resolver todas.
                    linked_rows=[candidate],
                )
            owner = read_t3_owners(state_db, candidate.path, now=now)
            age_hours = (
                None
                if owner.oldest_settled is None
                else max(
                    0.0,
                    (time.time() if now is None else now) - owner.oldest_settled,
                )
                / 3600
            )
            if not eligible:
                result = {
                    "status": "CONSERVADO",
                    "worktree": str(candidate.path),
                    "reason": reason,
                    "age_hours": age_hours,
                }
                print(f"CONSERVADO {candidate.path}: {reason}")
                results.append(result)
                continue
            result = _archive_candidate(
                candidate,
                motor_root=motor_root,
                archive_root=archive_root,
                state_db=state_db,
                apply=apply,
                now=now,
                flights_root=flights_root,
            )
            result["age_hours"] = age_hours
            results.append(result)
            if result.get("status") != "CONSERVADO":
                attempts += 1
            if result.get("status") == "DRY_RUN":
                print(f"ELEGIBLE DRY_RUN {candidate.path}: {reason}")
            elif result.get("status") != "RETIRADO":
                print(f"CONSERVADO {candidate.path}: {result.get('reason', reason)}")
        for result in results:
            age = result.get("age_hours")
            if age is not None and age > 24:
                print(f"AVISO: {result.get('worktree')} lleva asentado {age:.1f} horas")
        if stats is not None:
            stats.update(
                {
                    "mirados": len(results),
                    "elegibles": attempts,
                    "retirados": sum(
                        result.get("status") == "RETIRADO" for result in results
                    ),
                    "corte": corte,
                    "a_medias": len(broken)
                    + sum(
                        r.get("status") == "PARCIAL" or "sin_copia" in r
                        for r in results
                    ),
                }
            )
        return results
    finally:
        p7_common.release_lock(lock)


def build_parser() -> argparse.ArgumentParser:
    """Before: no command-line state exists.
    During: define the dry-run-by-default sweep contract and isolated test roots.
    After: return the parser used by :func:`main`.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--sweep", action="store_true", help="evaluar worktrees enlazados"
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="restaurar la retirada PARCIAL mas reciente",
    )
    parser.add_argument(
        "--apply", action="store_true", help="aplicar despues de reconsultar T3"
    )
    parser.add_argument("--max", type=int, default=10, dest="maximum")
    parser.add_argument("--motor-root", type=Path, default=MOTOR_ROOT)
    parser.add_argument(
        "--t3-root", type=Path, default=Path.home() / ".t3" / "worktrees"
    )
    parser.add_argument(
        "--extra-root",
        type=Path,
        action="append",
        dest="extra_roots",
        default=[],
        help="raiz adicional cuyos hijos directos se pueden evaluar",
    )
    parser.add_argument(
        "--state-db",
        type=Path,
        default=Path.home() / ".t3" / "userdata" / "statev2.sqlite",
    )
    parser.add_argument(
        "--archive-root", type=Path, default=Path("D:/flight_archive/worktrees")
    )
    parser.add_argument("--minutos-max", type=int, default=40, dest="maximum_minutes")
    parser.add_argument("--log", type=Path, default=None)
    parser.add_argument(
        "--flights-root",
        type=Path,
        default=None,
        help="raiz de vuelos cuyos registros protegen sesiones PAUSADA",
    )
    parser.add_argument(
        "--lista",
        type=Path,
        default=None,
        help="JSONL aprobado (ruta, rama, sha): solo se miran sus arboles",
    )
    parser.add_argument(
        "--huella", default=None, help="sha12 de la lista que se aprobo"
    )
    return parser


def main(argv: list[str] | None = None) -> int:  # noqa: C901
    """Before: argv is absent or contains a sweep/resume invocation.
    During: optionally redirect one complete pass to an existing log target,
        execute the read-only/default dry-run sweep, and append sweep evidence.
    After: return zero on a completed pass, or one on a fail-closed operational error.
    """
    import contextlib
    import traceback

    args = build_parser().parse_args(argv)
    if not args.sweep and not args.resume:
        build_parser().print_help()
        return 2
    stats: dict[str, Any] = {}

    def run_pass() -> int:
        """Before: parsed arguments and empty sweep statistics are available.
        During: execute resume or sweep and classify expected versus unexpected errors.
        After: return the pass rc without allowing an unexpected exception to escape.
        """
        try:
            if args.resume:
                result = resume_partial(args.archive_root, args.state_db)
                print(json.dumps(result, ensure_ascii=False, sort_keys=True))
                return 0
            if args.flights_root is None:
                if args.apply:
                    raise RetirementError(APPLY_NEEDS_FLIGHTS)
                print(PAUSED_NOT_CHECKED)
            approved = None
            if args.lista is not None:
                approved = read_approved_list(args.lista, args.huella or "")
            elif args.huella is not None:
                raise RetirementError(LIST_NOT_APPROVED)
            sweep(
                motor_root=args.motor_root.resolve(),
                t3_root=args.t3_root,
                state_db=args.state_db,
                archive_root=args.archive_root,
                apply=args.apply,
                maximum=args.maximum,
                maximum_minutes=args.maximum_minutes,
                stats=stats,
                extra_roots=args.extra_roots,
                flights_root=args.flights_root,
                approved=approved,
            )
        except (
            OSError,
            RetirementError,
            p7_common.ArchiveError,
            archive_tree.ArchiveTreeError,
        ) as exc:
            print(f"CONSERVADO: {exc}")
            return 1
        except Exception:
            traceback.print_exc()
            return 1
        return 1 if stats.get("a_medias") else 0

    def append_sweep_record(rc: int) -> int:
        """Before: this is a sweep completion or failure with archive root configured.
        During: append one atomic JSONL pass row only when the archive root exists.
        After: return the original rc or one when the pass register is not writable.
        """
        if not args.archive_root.is_dir():
            return rc
        row = {
            "ts": dt.datetime.now(dt.timezone.utc).isoformat(),
            "rc": rc,
            "aplicado": bool(args.apply) and stats.get("corte") != "espera",
            "mirados": None if rc != 0 else stats.get("mirados"),
            "elegibles": None if rc != 0 else stats.get("elegibles"),
            "retirados": None if rc != 0 else stats.get("retirados"),
            "corte": None if rc != 0 else stats.get("corte"),
        }
        try:
            p7_common.append_rows_atomic(
                args.archive_root / "barridos.jsonl",
                [json.dumps(row, sort_keys=True) + "\n"],
            )
        except (OSError, UnicodeError, p7_common.ArchiveError) as exc:
            print(
                f"CONSERVADO: registro de pasadas no escribible: {exc}", file=sys.stderr
            )
            return 1
        return rc

    if args.log is not None:
        try:
            handle = args.log.open("a", encoding="utf-8", newline="\n")
        except OSError as exc:
            print(f"CONSERVADO: log no abrible: {exc}", file=sys.stderr)
            if args.sweep and not args.resume:
                return append_sweep_record(1)
            return 1
        with (
            handle,
            contextlib.redirect_stdout(handle),
            contextlib.redirect_stderr(handle),
        ):
            print(f"=== {dt.datetime.now(dt.timezone.utc).isoformat()}")
            rc = run_pass()
            if args.sweep and not args.resume:
                rc = append_sweep_record(rc)
        return rc

    rc = run_pass()
    if args.sweep and not args.resume:
        rc = append_sweep_record(rc)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
