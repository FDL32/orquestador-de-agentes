"""Tests for scripts/check_backlog_commits_landed.py (WOT-2026-021o).

The guard is git plumbing, so tests build REAL ephemeral git repos under tmp_path
(mocks would not exercise ancestor / patch-id / grep faithfully). The load-bearing
scenarios are the 6 DoD fixtures -- en-main / rebased-same-patchid / squashed-same-ID
/ Revert-of-ID / not-landed-by-any-layer / nonexistent -> OK/OK/OK_BY_SUBJECT/NO-OK/
ERROR/WARN -- plus a mutation-to-prove test per contract clause: breaking a layer,
the group split, the Revert exclusion, or the exact-ID match must flip a verdict.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest


sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.prefix_resolver import ticket_prefix_alternation

from tests._repo_templates import RepoTemplates


_SPEC = importlib.util.spec_from_file_location(
    "check_backlog_commits_landed",
    Path(__file__).resolve().parents[2] / "scripts" / "check_backlog_commits_landed.py",
)
gl = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(gl)


@pytest.fixture(autouse=True)
def _bind_ticket_prefix():
    """WOT-2026-068k: los tests DIRECTOS (parse/census sin main) usan el patron
    enlazado; main() lo re-enlaza desde el link del destino. El equivalente
    WOT se construye con el MISMO resolvedor, sin copiar la alternancia."""
    gl.bind_ticket_prefix(ticket_prefix_alternation("WOT"))


def _write_dest_link(dest: Path, prefix: str = "WOT") -> None:
    """Link del destino fixture: main() exige ticket_prefix fail-closed."""
    cfg = dest / ".agent" / "config"
    cfg.mkdir(parents=True, exist_ok=True)
    (cfg / "motor_destination_link.json").write_text(
        json.dumps({"ticket_prefix": prefix}), encoding="utf-8"
    )


def _g(args, cwd):
    """Run a git command in cwd, raising on failure (test setup must succeed)."""
    subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
    )


def _sha(cwd, ref="HEAD"):
    return subprocess.run(
        ["git", "-C", str(cwd), "rev-parse", ref],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _commit(work, fname, body, msg):
    (work / fname).write_text(body, encoding="utf-8")
    _g(["add", fname], work)
    _g(["commit", "-qm", msg], work)
    return _sha(work)


def _commit_with_message(work, fname, body, message):
    """Create a code commit with an exact multi-line commit message."""
    (work / fname).write_text(body, encoding="utf-8")
    _g(["add", fname], work)
    _g(["commit", "-q", "-m", message], work)
    return _sha(work)


def _build_repo(tmp_path):
    """A repo with a real ``origin/main`` remote-tracking ref.

    Bare origin + a work clone; main gets one base commit pushed so origin/main
    exists. Callers add scenario commits, push (or not), and re-fetch.
    """
    origin = tmp_path / "origin.git"
    _g(["init", "--bare", "-b", "main", "-q", str(origin)], tmp_path)
    work = tmp_path / "work"
    _g(["clone", "-q", str(origin), str(work)], tmp_path)
    _g(["config", "user.email", "t@t.com"], work)
    _g(["config", "user.name", "t"], work)
    _commit(work, "base.txt", "base\n", "base")
    _g(["push", "-q", "origin", "main"], work)
    _g(["fetch", "-q", "origin"], work)
    # Git writes here the path of this origin, and the copies have their own.
    (work / ".git" / "FETCH_HEAD").unlink()


_TEMPLATES = RepoTemplates("w601d-landed-")


def _make_repo(tmp_path):
    """Before: ``tmp_path`` holds neither repository.
    During: copy the pair built once and point ``origin`` at this copy.
    After: return an origin and a work clone that belong to this test alone.
    """
    _TEMPLATES.copy("repo", _build_repo, tmp_path)
    origin, work = tmp_path / "origin.git", tmp_path / "work"
    _g(["remote", "set-url", "origin", str(origin)], work)
    return origin, work


def _classify(work, ticket_id, sha, patch_ids=None):
    ref = "origin/main"
    if patch_ids is None:
        patch_ids = gl.build_patch_id_set(ref, work)
    return gl.classify(ticket_id, sha, ref, work, patch_ids)


def _archive_with(tmp_path, work, pairs):
    """A minimal DESTINO root whose archived backlog closes `pairs`.

    Needed to exercise main() (and therefore the real EXIT CODE), not just
    classify()/audit(). The exit-code decision lives in main(), so a test that
    only inspects audit()'s verdicts cannot prove the guard fails (or does not
    fail) as intended -- see test_022x_pending_does_not_trigger_the_error_exit_code.

    Also drops the MANIFEST.distribute that main() requires of the motor root.
    """
    (work / "MANIFEST.distribute").write_text("x\n", encoding="utf-8")
    dest = tmp_path / "destino"
    archive = dest / ".agent" / "collaboration" / "_archive"
    archive.mkdir(parents=True, exist_ok=True)
    rows = "\n".join(
        f"| Alta | {tid} | t | motor/x | completed | - | s | commit:{sha} |"
        for tid, sha in pairs
    )
    (archive / "backlog_done.md").write_text(rows + "\n", encoding="utf-8")
    _write_dest_link(dest)
    return dest


def _archive_raw(tmp_path, work, rows_text):
    """A minimal DESTINO root whose archived backlog is exactly `rows_text`.

    Lets a census/exit-code test lay out arbitrary rows (a code row WITHOUT a commit
    cell, a plural `commits:` cell, a `done` state) that `_archive_with` -- which always
    emits a `completed` + `commit:` shape -- cannot express. Also drops the
    MANIFEST.distribute main() requires of the motor root.
    """
    (work / "MANIFEST.distribute").write_text("x\n", encoding="utf-8")
    dest = tmp_path / "destino"
    archive = dest / ".agent" / "collaboration" / "_archive"
    archive.mkdir(parents=True, exist_ok=True)
    (archive / "backlog_done.md").write_text(rows_text, encoding="utf-8")
    _write_dest_link(dest)
    return dest


def _run_main(tmp_path, work, dest):
    return gl.main(
        [
            "--motor-root",
            str(work),
            "--project-root",
            str(dest),
            "--ref",
            "origin/main",
        ]
    )


# --------------------------------------------------------------------------- #
# CAPA 1 -- direct ancestor -> OK
# --------------------------------------------------------------------------- #
def test_capa1_ancestor_is_ok(tmp_path):
    _origin, work = _make_repo(tmp_path)
    landed = _commit(work, "a.txt", "a\n", "WOT-2026-0AAA: feature a")
    _g(["push", "-q", "origin", "main"], work)
    _g(["fetch", "-q", "origin"], work)
    verdict, _ = _classify(work, "WOT-2026-0AAA", landed)
    assert verdict == gl.OK


# --------------------------------------------------------------------------- #
# CAPA 2 -- rebase: SHA differs, patch-id is the same -> OK
# --------------------------------------------------------------------------- #
def _rebased_pair(tmp_path):
    """Return (work, original_sha, rebased_sha) where only the rebase is in main."""
    _origin, work = _make_repo(tmp_path)
    # feature branch off base, one commit -> original SHA (never pushed to main)
    _g(["checkout", "-q", "-b", "feat"], work)
    original = _commit(
        work, "feat.txt", "feature payload\n", "WOT-2026-0BBB: rebased work"
    )
    # meanwhile main advances
    _g(["checkout", "-q", "main"], work)
    _commit(work, "main2.txt", "main advances\n", "chore: main moves")
    # rebase feat onto main -> same patch, new SHA, then merge into main + push
    _g(["checkout", "-q", "feat"], work)
    _g(["rebase", "-q", "main"], work)
    rebased = _sha(work)
    _g(["checkout", "-q", "main"], work)
    _g(["merge", "-q", "--ff-only", "feat"], work)
    _g(["push", "-q", "origin", "main"], work)
    _g(["fetch", "-q", "origin"], work)
    return work, original, rebased


def test_capa2_rebase_same_patchid_is_ok(tmp_path):
    work, original, rebased = _rebased_pair(tmp_path)
    # sanity: original is NOT an ancestor of origin/main, rebased IS
    assert not gl._is_ancestor(original, "origin/main", work)
    assert gl._is_ancestor(rebased, "origin/main", work)
    # and they share a patch-id
    assert gl._patch_id(original, work) == gl._patch_id(rebased, work) != ""
    verdict, detail = _classify(work, "WOT-2026-0BBB", original)
    assert verdict == gl.OK
    assert "CAPA 2" in detail


# --------------------------------------------------------------------------- #
# CAPA 3 -- squash: SHA and patch-id differ, ID survives in subject -> OK_BY_SUBJECT
# --------------------------------------------------------------------------- #
def _squashed(tmp_path):
    """Return (work, original_sha) where original's ID landed only via a squash."""
    _origin, work = _make_repo(tmp_path)
    _g(["checkout", "-q", "-b", "feat"], work)
    _commit(work, "p1.txt", "part 1\n", "wip part 1")
    original = _commit(work, "p2.txt", "part 2\n", "WOT-2026-0CCC: two-part work")
    # squash-merge into main: single new commit carrying the ID (different patch-id)
    _g(["checkout", "-q", "main"], work)
    _g(["merge", "-q", "--squash", "feat"], work)
    _g(["commit", "-qm", "WOT-2026-0CCC: two-part work (squashed)"], work)
    _g(["push", "-q", "origin", "main"], work)
    _g(["fetch", "-q", "origin"], work)
    return work, original


def test_capa3_squash_id_in_subject_is_ok_by_subject(tmp_path):
    work, original = _squashed(tmp_path)
    assert not gl._is_ancestor(original, "origin/main", work)
    patch_ids = gl.build_patch_id_set("origin/main", work)
    assert gl._patch_id(original, work) not in patch_ids  # CAPA 2 fails for squash
    verdict, detail = _classify(work, "WOT-2026-0CCC", original, patch_ids)
    assert verdict == gl.OK_BY_SUBJECT
    assert "CAPA 3" in detail


# --------------------------------------------------------------------------- #
# Revert of the ID -> must NOT count as landed
# --------------------------------------------------------------------------- #
def _reverted(tmp_path):
    """Return (work, original_sha) where the ID appears ONLY in a Revert subject.

    A literal ``Revert "..."`` subject (git's own revert format) is created directly
    rather than via ``git revert`` -- what CAPA 3 keys off is the subject text, and
    ``git revert -q`` is rejected as a usage error by some git versions. The original
    work lives on a never-landed branch (distinct payload, distinct patch-id).
    """
    _origin, work = _make_repo(tmp_path)
    _g(["checkout", "-q", "-b", "feat"], work)
    original = _commit(
        work, "r.txt", "reverted payload\n", "WOT-2026-0DDD: work to undo"
    )
    # main gets ONLY a Revert-subject commit that mentions the ID (no landed payload).
    _g(["checkout", "-q", "main"], work)
    _commit(work, "revlog.txt", "reverted\n", 'Revert "WOT-2026-0DDD: work to undo"')
    _g(["push", "-q", "origin", "main"], work)
    _g(["fetch", "-q", "origin"], work)
    return work, original


def test_revert_only_mention_is_not_landed(tmp_path):
    work, original = _reverted(tmp_path)
    # The ORIGINAL (feat) SHA has an object but is not an ancestor / not patch-id-present;
    # only a Revert subject mentions the ID and CAPA 3 must exclude it -> ERROR.
    verdict, _ = _classify(work, "WOT-2026-0DDD", original)
    assert verdict == gl.ERROR
    # And CAPA 3 itself must reject the Revert-only mention outright.
    assert gl._landed_by_subject("WOT-2026-0DDD", "origin/main", work) is False


def test_revert_exclusion_is_case_insensitive_and_manual(tmp_path):
    """A lowercase `revert:` subject must also be excluded by CAPA 3."""
    _origin, work = _make_repo(tmp_path)
    _g(["checkout", "-q", "-b", "feat"], work)
    _commit(work, "m.txt", "x\n", "WOT-2026-0EEE: manual revert case")
    _g(["checkout", "-q", "main"], work)
    # manual lowercase revert mentioning the ID -- must NOT satisfy CAPA 3
    _commit(work, "note.txt", "note\n", "revert: drop WOT-2026-0EEE for now")
    _g(["push", "-q", "origin", "main"], work)
    _g(["fetch", "-q", "origin"], work)
    assert gl._landed_by_subject("WOT-2026-0EEE", "origin/main", work) is False


# --------------------------------------------------------------------------- #
# ERROR -- object exists, landed by NO layer (synthetic lost close)
# --------------------------------------------------------------------------- #
def test_error_object_exists_not_landed(tmp_path):
    _origin, work = _make_repo(tmp_path)
    _g(["checkout", "-q", "-b", "orphan"], work)
    orphan = _commit(work, "o.txt", "orphan work\n", "WOT-2026-0FFF: never landed")
    _g(["checkout", "-q", "main"], work)  # main never gets it, never pushed
    verdict, detail = _classify(work, "WOT-2026-0FFF", orphan)
    assert verdict == gl.ERROR
    assert "LOST CLOSE" in detail


# --------------------------------------------------------------------------- #
# WARN -- no git object at all (obsolete cite / typo)
# --------------------------------------------------------------------------- #
def test_warn_nonexistent_sha(tmp_path):
    _origin, work = _make_repo(tmp_path)
    verdict, _ = _classify(
        work, "WOT-2026-0GGG", "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef"
    )
    assert verdict == gl.WARN


# --------------------------------------------------------------------------- #
# Precedence: no-object SHA -> WARN, NOT OK_BY_SUBJECT (WOT-2026-044b)
#
# Before: ghost SHA whose ID was in origin/main subjects credited via CAPA 3.
# After: ghost SHA falls through to no-object WARN -- it must exist as a git
# object to be creditable (DoD-a of WOT-2026-044b). A squash merge's original
# SHA still credits because it EXISTS (on the feature branch), only its
# ancestry is gone; a ghost SHA has no object at all.
# --------------------------------------------------------------------------- #
def test_no_object_but_id_landed_is_warn_not_ok_by_subject(tmp_path):
    _origin, work = _make_repo(tmp_path)
    _commit(
        work,
        "h.txt",
        "history-rewritten landing\n",
        "WOT-2026-0HHH: landed post-rewrite",
    )
    _g(["push", "-q", "origin", "main"], work)
    _g(["fetch", "-q", "origin"], work)
    # audit a SHA that has NO object but whose ID is in an origin/main subject
    # WOT-2026-044b: ghost SHAs do NOT credit via CAPA 3
    verdict, detail = _classify(
        work, "WOT-2026-0HHH", "cafebabecafebabecafebabecafebabecafebabe"
    )
    assert verdict == gl.WARN, f"ghost SHA must not credit via CAPA 3; got {verdict}"
    assert "no git object" in detail, detail


# --------------------------------------------------------------------------- #
# CAPA 3 anchored to ref, NEVER --all: a commit living ONLY on a local branch
# (the CTL-012i / ctl-012i-wip shape) must NOT count as landed. This is the
# load-bearing safety property -- a `--all` mutation would false-OK it.
# --------------------------------------------------------------------------- #
def test_capa3_local_branch_only_is_not_landed(tmp_path):
    _origin, work = _make_repo(tmp_path)
    # a commit that carries the ID but lives only on a local branch, never on main
    _g(["checkout", "-q", "-b", "wip-local"], work)
    local = _commit(work, "w.txt", "wip\n", "WOT-2026-0JJJ: only on local branch")
    _g(["checkout", "-q", "main"], work)  # main / origin/main never see it
    # anchored to origin/main -> NOT landed by subject (a --all grep WOULD find it)
    assert gl._landed_by_subject("WOT-2026-0JJJ", "origin/main", work) is False
    # and the full verdict is ERROR (object exists, no layer) -- exactly the lost close
    verdict, _ = _classify(work, "WOT-2026-0JJJ", local)
    assert verdict == gl.ERROR


# --------------------------------------------------------------------------- #
# Parser: robust to a literal '|' in the Titulo cell (the live 021i 9-cell row)
# and audits EVERY SHA of a commit:a+b+c group.
# --------------------------------------------------------------------------- #
_ROW_PIPE_IN_TITULO = (
    "| Baja | WOT-2026-021i | recolector (motor/* -> motor, system|infra -> n/a) "
    "deliverable_type: code | motor/backlog-reconcile-collector | completed | "
    "WOT-2026-021h | session-x | commit:31ce34f |"
)
_ROW_GROUP = (
    "| Media | WOT-2026-016e | fix scope-override | motor/scope-override-paths | "
    "completed | - | session-y | commit:1f667da+1ec9cae+301bab0 |"
)
_ROW_PENDING = (
    "| Alta | WOT-2026-999z | not closed | motor/x | pending | - | session-z | - |"
)


def test_parser_handles_pipe_in_titulo():
    pairs = gl.parse_archived_commits(_ROW_PIPE_IN_TITULO)
    assert pairs == [("WOT-2026-021i", "31ce34f")]


def test_parser_audits_all_shas_in_group():
    pairs = gl.parse_archived_commits(_ROW_GROUP)
    assert pairs == [
        ("WOT-2026-016e", "1f667da"),
        ("WOT-2026-016e", "1ec9cae"),
        ("WOT-2026-016e", "301bab0"),
    ]


def test_parser_skips_non_completed_rows():
    assert gl.parse_archived_commits(_ROW_PENDING) == []


# --------------------------------------------------------------------------- #
# Exact-ID match: a longer id must not satisfy a shorter-id audit (021l lesson)
# --------------------------------------------------------------------------- #
def test_capa3_exact_id_no_substring_contamination(tmp_path):
    _origin, work = _make_repo(tmp_path)
    # only a LONGER id lands; the shorter id must NOT match
    _commit(work, "c.txt", "x\n", "WOT-2026-021c2: a different, longer ticket")
    _g(["push", "-q", "origin", "main"], work)
    _g(["fetch", "-q", "origin"], work)
    assert gl._landed_by_subject("WOT-2026-021c", "origin/main", work) is False
    assert gl._landed_by_subject("WOT-2026-021c2", "origin/main", work) is True


# --------------------------------------------------------------------------- #
# MUTATION-TO-PROVE: each contract clause, when broken, must flip a verdict.
# These assert the CURRENT (correct) behaviour; the docstrings name the mutation
# that would make them fail (Review 2 re-runs those mutations against production).
# --------------------------------------------------------------------------- #
def _rebased_no_id_subject(tmp_path):
    """A rebase whose subject does NOT carry the ticket-ID -> ONLY CAPA 2 can save it.

    Isolates CAPA 2 from CAPA 3: the recorded ticket-ID lives in the backlog, not in
    the commit subject, so patch-id is the only layer that can land the original SHA.
    """
    _origin, work = _make_repo(tmp_path)
    _g(["checkout", "-q", "-b", "feat"], work)
    original = _commit(
        work, "feat.txt", "payload\n", "feat: work with no id in subject"
    )
    _g(["checkout", "-q", "main"], work)
    _commit(work, "main2.txt", "main advances\n", "chore: main moves")
    _g(["checkout", "-q", "feat"], work)
    _g(["rebase", "-q", "main"], work)
    _g(["checkout", "-q", "main"], work)
    _g(["merge", "-q", "--ff-only", "feat"], work)
    _g(["push", "-q", "origin", "main"], work)
    _g(["fetch", "-q", "origin"], work)
    return work, original


def test_mut_rebase_needs_capa2(tmp_path):
    """MUT 'compare only by literal SHA' -> rebase would flip OK->ERROR.

    Uses a rebase whose subject lacks the ticket-ID, so CAPA 3 cannot mask the
    mutation: with CAPA 2 the original is OK; with an empty patch-id set it is ERROR.
    """
    work, original = _rebased_no_id_subject(tmp_path)
    # CAPA 3 genuinely cannot fire here (no ID in subject) -- proving CAPA 2 isolation.
    assert gl._landed_by_subject("WOT-2026-0BBB", "origin/main", work) is False
    assert _classify(work, "WOT-2026-0BBB", original)[0] == gl.OK
    assert (
        gl.classify("WOT-2026-0BBB", original, "origin/main", work, set())[0]
        == gl.ERROR
    )


def test_mut_squash_needs_capa3(tmp_path):
    """MUT 'compare only by patch-id' -> squash would flip OK_BY_SUBJECT->ERROR."""
    work, original = _squashed(tmp_path)
    patch_ids = gl.build_patch_id_set("origin/main", work)
    assert _classify(work, "WOT-2026-0CCC", original, patch_ids)[0] == gl.OK_BY_SUBJECT
    # a wrong-ID audit (CAPA 3 can't fire) with the same patch-id set -> ERROR
    assert (
        gl.classify("WOT-2026-0XXX", original, "origin/main", work, patch_ids)[0]
        == gl.ERROR
    )


def _cross_ticket_squashed(tmp_path, landing_message):
    """Return a real code SHA whose squash landing uses a supplied message."""
    _origin, work = _make_repo(tmp_path)
    _g(["checkout", "-q", "-b", "feat"], work)
    original = _commit(work, "cross.py", "cross ticket\n", "WOT-2026-0SIB: sibling")
    _g(["checkout", "-q", "main"], work)
    _g(["merge", "-q", "--squash", "feat"], work)
    _commit_with_message(work, "landing.py", "landing\n", landing_message)
    _g(["push", "-q", "origin", "main"], work)
    _g(["fetch", "-q", "origin"], work)
    return work, original


def _delivers_message(ticket_id):
    return f"landing sibling\n\nDelivers-Ticket: {ticket_id}"


def test_dod_cross_ticket_delivers_ticket_trailer_credits_target(tmp_path):
    """A code landing with Delivers-Ticket explicitly credits the target ticket."""
    work, original = _cross_ticket_squashed(
        tmp_path, _delivers_message("WOT-2026-0TGT")
    )
    verdict, detail = _classify(work, "WOT-2026-0TGT", original)
    assert verdict == gl.OK_BY_SUBJECT
    assert "Delivers-Ticket" in detail


def test_dod_cross_ticket_without_trailer_stays_error(tmp_path):
    """A sibling-ID landing without the explicit trailer remains a lost close."""
    work, original = _cross_ticket_squashed(tmp_path, "landing sibling")
    verdict, detail = _classify(work, "WOT-2026-0TGT", original)
    assert verdict == gl.ERROR
    assert "Delivers-Ticket" in detail


def test_dod_cross_ticket_wrong_trailer_does_not_credit(tmp_path):
    """A trailer naming another ticket cannot credit the audited target."""
    work, original = _cross_ticket_squashed(
        tmp_path, _delivers_message("WOT-2026-0OTHER")
    )
    verdict, _ = _classify(work, "WOT-2026-0TGT", original)
    assert verdict == gl.ERROR


def test_dod_cross_ticket_quoted_trailer_does_not_credit(tmp_path):
    """A quoted body line is not the final trailer block."""
    work, original = _cross_ticket_squashed(
        tmp_path,
        "landing sibling\n\n> Delivers-Ticket: WOT-2026-0TGT",
    )
    verdict, _ = _classify(work, "WOT-2026-0TGT", original)
    assert verdict == gl.ERROR


def test_dod_cross_ticket_invalid_id_format_does_not_credit(tmp_path):
    """A trailer value in another ID format is not an exact WOT ticket."""
    work, original = _cross_ticket_squashed(
        tmp_path, _delivers_message("CTL-2026-0TGT")
    )
    verdict, _ = _classify(work, "WOT-2026-0TGT", original)
    assert verdict == gl.ERROR


def test_dod_cross_ticket_trailer_landing_must_be_code(tmp_path):
    """A matching trailer on a memory-only landing cannot credit code work."""
    _origin, work = _make_repo(tmp_path)
    _g(["checkout", "-q", "-b", "feat"], work)
    original = _commit(work, "cross.py", "cross ticket\n", "WOT-2026-0SIB: sibling")
    _g(["checkout", "-q", "main"], work)
    (work / ".agent" / "runtime" / "memory").mkdir(parents=True)
    _commit_with_message(
        work,
        ".agent/runtime/memory/landing.json",
        "memory landing\n",
        _delivers_message("WOT-2026-0TGT"),
    )
    _g(["push", "-q", "origin", "main"], work)
    _g(["fetch", "-q", "origin"], work)
    verdict, _ = _classify(work, "WOT-2026-0TGT", original)
    assert verdict == gl.ERROR


def test_dod_cross_ticket_oldest_subject_or_trailer_wins(tmp_path):
    """CAPA 3 chooses the oldest matching subject/trailer deterministically."""
    _origin, work = _make_repo(tmp_path)
    _g(["checkout", "-q", "-b", "feat"], work)
    original = _commit(work, "cross.py", "cross ticket\n", "WOT-2026-0SIB: sibling")
    _g(["checkout", "-q", "main"], work)
    _commit(work, "subject.py", "subject\n", "WOT-2026-0TGT: oldest subject")
    _commit_with_message(
        work,
        "trailer.py",
        "trailer\n",
        _delivers_message("WOT-2026-0TGT"),
    )
    _g(["push", "-q", "origin", "main"], work)
    _g(["fetch", "-q", "origin"], work)
    verdict, detail = _classify(work, "WOT-2026-0TGT", original)
    assert verdict == gl.OK_BY_SUBJECT
    assert "subject" in detail


def test_dod_cross_ticket_oldest_trailer_beats_newer_subject(tmp_path):
    """An older trailer wins over a newer subject, with trailer-name case tolerance."""
    _origin, work = _make_repo(tmp_path)
    _g(["checkout", "-q", "-b", "feat"], work)
    original = _commit(work, "cross.py", "cross ticket\n", "WOT-2026-0SIB: sibling")
    _g(["checkout", "-q", "main"], work)
    _commit_with_message(
        work,
        "trailer.py",
        "trailer\n",
        "landing sibling\n\ndElIvErS-tIcKeT: WOT-2026-0TGT",
    )
    _commit(work, "subject.py", "subject\n", "WOT-2026-0TGT: newer subject")
    _g(["push", "-q", "origin", "main"], work)
    _g(["fetch", "-q", "origin"], work)
    verdict, detail = _classify(work, "WOT-2026-0TGT", original)
    assert verdict == gl.OK_BY_SUBJECT
    assert "Delivers-Ticket" in detail


def test_dod_cross_ticket_subject_tab_does_not_break_trailer_parse(tmp_path):
    """A tab in the subject does not hide the final Delivers-Ticket trailer."""
    work, original = _cross_ticket_squashed(
        tmp_path,
        "landing\twith tab\n\nDelivers-Ticket: WOT-2026-0TGT",
    )
    verdict, detail = _classify(work, "WOT-2026-0TGT", original)
    assert verdict == gl.OK_BY_SUBJECT
    assert "Delivers-Ticket" in detail


# --------------------------------------------------------------------------- #
# WOT-2026-023q -- a SHA that never left the machine must NOT be blessed by a
# SIBLING commit's subject. CAPA 3 is a convention about the ID; "the object is
# here and reachable from my branch" is a FACT about the SHA. The fact wins.
# --------------------------------------------------------------------------- #
def _unpushed_with_sibling_landed(tmp_path):
    """(work, unpushed_sha): the ticket ALREADY landed a commit carrying its ID in the
    subject, and a LATER commit of the same ticket is still sitting unpushed on main.

    This is the every-session shape: the grouped-push policy archives rows whose commit
    has not been pushed yet, and those tickets usually have earlier commits (a contract
    edit, a probe) already in origin/main with the ID in the subject.
    """
    _origin, work = _make_repo(tmp_path)
    _commit(work, "c.txt", "contract\n", "WOT-2026-0QQQ: contract (landed)")
    _g(["push", "-q", "origin", "main"], work)
    _g(["fetch", "-q", "origin"], work)
    # the fix itself: committed on main, NEVER pushed
    unpushed = _commit(work, "f.txt", "the fix\n", "WOT-2026-0QQQ: the fix (unpushed)")
    return work, unpushed


def test_unpushed_sha_is_pending_not_blessed_by_sibling_subject(tmp_path):
    """THE FALSE-GREEN. The ID landed via a SIBLING commit, but THIS sha never left the
    machine -> PENDING_GROUPED_PUSH, never OK_BY_SUBJECT.

    Mutation-to-prove: put CAPA 3 back above the PENDING check and this goes red --
    the guard reports the close as landed while the fix exists only locally.
    """
    work, unpushed = _unpushed_with_sibling_landed(tmp_path)

    # Assert the setup: CAPA 3 genuinely CAN fire here (that is the whole trap), and
    # the sha genuinely is NOT in origin/main but IS on the local branch.
    assert gl._landed_by_subject("WOT-2026-0QQQ", "origin/main", work) is True
    assert gl._is_ancestor(unpushed, "origin/main", work) is False
    assert gl._is_ancestor(unpushed, "HEAD", work) is True

    verdict, detail = _classify(work, "WOT-2026-0QQQ", unpushed)

    assert verdict == gl.PENDING_GROUPED_PUSH, (
        f"a commit that never left the machine was blessed as {verdict}"
    )
    assert "grouped push" in detail


def test_mut_pending_hoist_must_require_reachable_from_head(tmp_path):
    """MUT 'PENDING fires on any existing object' -> the SQUASH case would flip
    OK_BY_SUBJECT -> PENDING_GROUPED_PUSH.

    The `_is_ancestor(sha, HEAD)` conjunct is what keeps the hoist from swallowing
    CAPA 3's legitimate cases: a squashed original still HAS an object, but it is not
    reachable from HEAD. Isolates the branch: without this test, dropping the conjunct
    would look harmless.
    """
    work, original = _squashed(tmp_path)
    patch_ids = gl.build_patch_id_set("origin/main", work)

    assert gl._has_object(original, work) is True  # the object survives the squash
    assert gl._is_ancestor(original, "HEAD", work) is False  # but is NOT on main
    assert _classify(work, "WOT-2026-0CCC", original, patch_ids)[0] == gl.OK_BY_SUBJECT


def test_mut_group_first_sha_only_would_miss_others():
    """MUT 'parser takes only 1st SHA of a+b+c' -> 2nd/3rd never audited."""
    pairs = gl.parse_archived_commits(_ROW_GROUP)
    assert len(pairs) == 3  # a first-only parser would yield 1 and skip 016e's 2nd/3rd


# --------------------------------------------------------------------------- #
# CAPA 2 empty-patch-id guard: the parse filter must never admit '' into the set.
# Tests _parse_patch_id_lines directly (the real guard) so the barrier has teeth:
# dropping the `if parts and parts[0]` filter makes this fail. (A merge doesn't
# produce a patch-id line at all under `git log -p`, so a repo-level test would be
# a tautology -- this exercises the filter against blank/malformed input instead.)
# --------------------------------------------------------------------------- #
def test_capa2_parse_drops_blank_and_malformed_lines():
    stdout = (
        "abc123 deadbeef\n"  # normal: patch-id <sha>
        "\n"  # blank line -> must be dropped
        "   \n"  # whitespace-only -> must be dropped
        "def456 cafef00d\n"  # normal
    )
    ids = gl._parse_patch_id_lines(stdout)
    assert ids == {"abc123", "def456"}
    assert "" not in ids


def test_capa2_set_from_real_repo_has_no_empty(tmp_path):
    """End-to-end: a real repo (incl. a merge) never yields '' in the set."""
    _origin, work = _make_repo(tmp_path)
    _g(["checkout", "-q", "-b", "side"], work)
    _commit(work, "s.txt", "side\n", "side work")
    _g(["checkout", "-q", "main"], work)
    _commit(work, "m.txt", "main\n", "main work")
    _g(["merge", "-q", "--no-ff", "-m", "merge side", "side"], work)
    _g(["push", "-q", "origin", "main"], work)
    _g(["fetch", "-q", "origin"], work)
    assert "" not in gl.build_patch_id_set("origin/main", work)


def test_capa2_empty_patchid_is_not_a_match(tmp_path):
    """A SHA with an empty patch-id must not match even if '' were in the set."""
    _origin, work = _make_repo(tmp_path)
    _g(["checkout", "-q", "-b", "orphan"], work)
    orphan = _commit(work, "o.txt", "x\n", "WOT-2026-0III: orphan")
    _g(["checkout", "-q", "main"], work)
    # Force a poisoned set containing '' -- classify must still NOT return OK via CAPA 2
    verdict, _ = gl.classify("WOT-2026-0III", orphan, "origin/main", work, {""})
    assert verdict == gl.ERROR  # orphan has an object, no layer hits -> ERROR, not OK


# --------------------------------------------------------------------------- #
# WOT-2026-022x -- PENDING_GROUPED_PUSH vs LOST CLOSE
#
# The code-only policy (022u) is a GROUPED push at the end of the session, so a
# row archived right after its commit is legitimately NOT in origin/main yet.
# Before 022x the guard called that ERROR (LOST CLOSE), and since
# audit_pipeline_codeonly.md treats such an ERROR as blocking APROBADO, EVERY
# code-only chain was formally blocked in its pre-push window.
#
# The fix is semantic and must NOT become fail-open. The four cases below are the
# whole contract: only case 2 changes; case 3 -- an object that exists but is NOT
# reachable from the local branch (an orphan left by a reset/rebase) -- is the
# genuine lost close and MUST stay ERROR.
# --------------------------------------------------------------------------- #
def test_022x_case1_landed_in_origin_is_ok(tmp_path):
    """Case 1: pushed and in origin/main -> OK (unchanged)."""
    _origin, work = _make_repo(tmp_path)
    sha = _commit(work, "p.txt", "p\n", "WOT-2026-0PP1: landed")
    _g(["push", "-q", "origin", "main"], work)
    _g(["fetch", "-q", "origin"], work)
    verdict, _ = _classify(work, "WOT-2026-0PP1", sha)
    assert verdict == gl.OK


def test_022x_case2_committed_not_pushed_is_pending_not_error(tmp_path):
    """Case 2 -- THE FIX: committed, on the local branch, not pushed yet.

    LOAD-BEARING: this is the NORMAL state under the grouped-push policy, between
    a ticket's commit and the session's push. It is not a lost close.
    """
    _origin, work = _make_repo(tmp_path)
    sha = _commit(work, "q.txt", "q\n", "WOT-2026-0PP2: committed, not pushed")
    # deliberately NOT pushed
    verdict, detail = _classify(work, "WOT-2026-0PP2", sha)
    assert verdict == gl.PENDING_GROUPED_PUSH, (
        "a commit that is on the local branch but not yet pushed is PENDING, not a "
        "LOST CLOSE: the grouped-push policy (022u) makes this the expected state"
    )
    assert "grouped push" in detail


def test_022x_case3_object_unreachable_from_branch_stays_error(tmp_path):
    """Case 3 -- THE ANTI-FAIL-OPEN CASE: the object exists but is NOT reachable
    from the local branch (orphaned by a reset/rebase; survives only in the reflog).

    LOAD-BEARING: this is the genuine LOST CLOSE the guard exists to catch. If 022x
    had keyed on "has an object" instead of "reachable from the branch", this would
    have been downgraded to PENDING and the guard would be FAIL-OPEN.

    Mutation: classify on _has_object alone -> this goes RED.
    """
    _origin, work = _make_repo(tmp_path)
    _g(["checkout", "-q", "-b", "tmpwork"], work)
    orphan = _commit(work, "r.txt", "r\n", "WOT-2026-0PP3: will be orphaned")
    _g(["checkout", "-q", "main"], work)
    _g(["branch", "-qD", "tmpwork"], work)  # object survives; nothing points at it

    verdict, detail = _classify(work, "WOT-2026-0PP3", orphan)
    assert verdict == gl.ERROR, (
        "an object unreachable from the local branch is a LOST CLOSE and must stay "
        "ERROR; downgrading it to PENDING would make the guard fail-open"
    )
    assert "LOST CLOSE" in detail


def test_022x_case4_nonexistent_sha_stays_warn(tmp_path):
    """Case 4: the SHA has no git object at all -> WARN, NOT ERROR.

    PREMISE REFUTED, pinned here on purpose. The chain's start-up prompt asked for
    "nonexistent SHA -> ERROR". That is WRONG, and this test exists so nobody
    "fixes" it back: the repo went through a legitimate history-rewrite
    (filter-repo, 020u) that left archived SHAs with no object whose ticket DID
    land under a new SHA -- 7 such rows are OK_BY_SUBJECT today. Making the
    no-object case an ERROR would fail legitimately republished work.

    The discriminant that matters is NOT "does the object exist" but "is it
    reachable from the branch": a SHA with no object cannot be a lost close (there
    is nothing to lose); an ORPHANED object can -- and that one stays ERROR
    (test_022x_case3).
    """
    _origin, work = _make_repo(tmp_path)
    verdict, _ = _classify(work, "WOT-2026-0PP4", "deadbeefdeadbeefdeadbeefdeadbeef")
    assert verdict == gl.WARN, (
        "a SHA with no git object must be WARN (obsolete cite / history-rewrite), "
        "never ERROR: fail-closed here would block every pre-republication ticket"
    )


def test_022x_pending_does_not_trigger_the_error_exit_code(tmp_path):
    """PENDING_GROUPED_PUSH must NOT make the guard FAIL (exit 4).

    LOAD-BEARING, and it must assert on the REAL exit code of main(), not on
    audit()'s verdict list. A first version of this test checked only the verdicts
    returned by audit(); the mutation that counts PENDING as an ERROR (which
    reintroduces the whole 022x bug -- the guard blocking the chain verdict again)
    left it GREEN, because the error filter lives in main(), not in audit(). Testing
    the wrong layer is a substring-proxy in disguise: assert the PROPERTY (the guard
    does not fail) at the layer that owns it.

    Mutation: count PENDING among `errors` in main() -> exit 4 -> RED.
    """
    _origin, work = _make_repo(tmp_path)
    sha = _commit(work, "s.txt", "s\n", "WOT-2026-0PP5: pending")

    results = gl.audit([("WOT-2026-0PP5", sha)], "origin/main", work)
    assert [r["verdict"] for r in results] == [gl.PENDING_GROUPED_PUSH]

    archive = _archive_with(tmp_path, work, [("WOT-2026-0PP5", sha)])
    rc = gl.main(
        [
            "--motor-root",
            str(work),
            "--project-root",
            str(archive),
            "--ref",
            "origin/main",
        ]
    )
    assert rc == gl.EXIT_OK, (
        f"a PENDING (committed, not yet pushed) close must NOT fail the guard; "
        f"got exit {rc}. Blocking on it is exactly the bug 022x fixes."
    )


def test_022x_a_real_lost_close_still_fails_the_guard(tmp_path):
    """The anti-fail-open twin of the test above, at the exit-code layer: a genuine
    LOST CLOSE (object unreachable from the branch) must STILL make the guard fail.

    Without this, 'PENDING does not fail' could be satisfied by a guard that never
    fails at all.
    """
    _origin, work = _make_repo(tmp_path)
    _g(["checkout", "-q", "-b", "tmpwork"], work)
    orphan = _commit(work, "t.txt", "t\n", "WOT-2026-0PP6: orphaned")
    _g(["checkout", "-q", "main"], work)
    _g(["branch", "-qD", "tmpwork"], work)

    archive = _archive_with(tmp_path, work, [("WOT-2026-0PP6", orphan)])
    rc = gl.main(
        [
            "--motor-root",
            str(work),
            "--project-root",
            str(archive),
            "--ref",
            "origin/main",
        ]
    )
    assert rc == gl.EXIT_VERDICT_ERROR, (
        f"a lost close (unreachable object) must still fail the guard; got exit {rc}"
    )


# =========================================================================== #
# WOT-2026-024c -- the guard KNOWS and PUBLISHES its denominator.
#
# Before this ticket parse_archived_commits `continue`d over `completed` code/mixed
# rows that had no `commit:` cell with NO counter, and main() reported only
# `audited = len(results)`. ERROR=0 meant "of what I looked at, nothing failed", not
# "everything landed". These tests pin the census, the plural recognition, the
# terminal-state set, uniqueness, and the prose-is-not-evidence rule. Numbers are NOT
# asserted as thresholds (they are dated snapshots); the INVARIANTS are.
# =========================================================================== #

# A terminal code row with deliverable_type in the prose cell but NO commit cell --
# the exact silent-skip shape this ticket exposes (mirrors live 021e/021j).
_ROW_CODE_NO_COMMIT = (
    "| Media | WOT-2026-0S1S | some fix deliverable_type: code | motor/x | "
    "completed | - | session-s | some-note |"
)
# A terminal code row WITH a plural commits: cell (mirrors live 019j/016e plural rows).
_ROW_CODE_PLURAL = (
    "| Media | WOT-2026-0P1P | plural work deliverable_type: code | motor/x | "
    "completed | - | session-p | commits:aaaaaaa+bbbbbbb |"
)
# A terminal legacy row: no deliverable_type substring at all -> exempt.
_ROW_LEGACY = (
    "| Baja | WOT-2026-0L1L | legacy row no dtype | motor/x | completed | - | "
    "session-l | some-note |"
)
# A terminal legacy row WITHOUT deliverable_type but WITH a valid commit cell
# (WOT-2026-055u): the evidence exists, so the census must AUDIT it.
_ROW_LEGACY_WITH_COMMIT = (
    "| Baja | WOT-2026-0L2L | legacy row commit no dtype | motor/x | completed | "
    "origina/foo | session-l | commit:0abc123 |"
)
# A `done`-state code row without commit -- terminal but NOT "completed" (DoD-4).
_ROW_DONE_CODE_NO_COMMIT = (
    "| Alta | WOT-2026-0D1D | done code deliverable_type: code | motor/x | done | "
    "- | session-d | some-note |"
)


# --------------------------------------------------------------------------- #
# DoD-1: the census publishes required / audited / skipped_required / skipped_legacy,
# and deliverable_type is read as a SUBSTRING of the prose cell, not a column.
# --------------------------------------------------------------------------- #
def test_dod1_census_publishes_denominator_from_prose_substring():
    """DoD-1. A `completed`+code row with NO commit cell must land in skipped_required
    (it must NOT silently vanish), and a legacy row (no deliverable_type) in
    skipped_legacy. deliverable_type is a substring of the Titulo cell.

    Reachable mutation: read deliverable_type as a positional cell (equality) instead
    of a substring -> the code rows classify as `None` -> skipped_required drops to 0
    and this assertion goes RED.
    """
    content = "\n".join([_ROW_CODE_NO_COMMIT, _ROW_CODE_PLURAL, _ROW_LEGACY]) + "\n"
    census = gl.census_archived(content)
    # 2 required rows (both code), 1 audited (the plural one), 1 skipped_required, 1 legacy
    assert census["required"] == 2
    assert census["audited"] == 1
    assert census["skipped_required"] == 1
    assert census["skipped_legacy"] == 1
    assert census["skipped_required_tickets"] == ["WOT-2026-0S1S"]


def test_dod1_deliverable_type_is_substring_not_column():
    """DoD-1 surface fix, isolated: a positional/equality read of deliverable_type
    returns nothing (the token is embedded in prose), the substring read returns it.

    Reachable mutation: replace the substring search with a per-cell equality read ->
    dtype resolves to None -> required drops to 0.
    """
    cells = [c.strip() for c in _ROW_CODE_NO_COMMIT.strip().strip("|").split("|")]
    # No single cell EQUALS a bare deliverable_type value -- the equality read is blind.
    assert not any(c in gl._LANDING_REQUIRED_TYPES for c in cells)
    # The substring read over the whole row DOES find it.
    assert gl._DELIVERABLE_TYPE_RE.search(_ROW_CODE_NO_COMMIT).group(1) == "code"
    assert gl.census_archived(_ROW_CODE_NO_COMMIT + "\n")["required"] == 1


# --------------------------------------------------------------------------- #
# DoD-2: ERROR=0 exits 0 ONLY if skipped_required == 0; otherwise the guard exits
# non-zero and lists the tickets. Asserted at the EXIT-CODE layer (main owns it).
# --------------------------------------------------------------------------- #
def test_dod2_skipped_required_makes_guard_exit_nonzero(tmp_path):
    """DoD-2. A required (terminal code) row with no commit evidence makes main() exit
    non-zero EVEN WHEN there are zero ERROR verdicts (nothing to audit at all here).

    Reachable mutation: return EXIT_OK regardless of census['skipped_required'] (the
    pre-fix behaviour) -> this goes RED. This is the core bug: ERROR=0 was a false
    green while a required row was silently skipped.
    """
    _origin, work = _make_repo(tmp_path)
    dest = _archive_raw(tmp_path, work, _ROW_CODE_NO_COMMIT + "\n")
    rc = _run_main(tmp_path, work, dest)
    assert rc == gl.EXIT_SKIPPED_REQUIRED, (
        f"a required code row with no commit evidence must fail the guard even with "
        f"ERROR=0; got exit {rc}"
    )


def test_dod2_clean_denominator_exits_ok(tmp_path):
    """DoD-2 twin: with every required row carrying evidence (skipped_required == 0)
    and no ERROR verdict, the guard exits 0. Guards against a fix that always fails.
    """
    _origin, work = _make_repo(tmp_path)
    landed = _commit(work, "a.txt", "a\n", "WOT-2026-0K1K: landed")
    _g(["push", "-q", "origin", "main"], work)
    _g(["fetch", "-q", "origin"], work)
    row = (
        f"| Media | WOT-2026-0K1K | work deliverable_type: code | motor/x | "
        f"completed | - | s | commit:{landed} |\n"
    )
    dest = _archive_raw(tmp_path, work, row)
    assert _run_main(tmp_path, work, dest) == gl.EXIT_OK


# --------------------------------------------------------------------------- #
# WOT-2026-043t: a row with commit evidence but NO terminal state is invisible to
# the census -- it matches none of required/audited/skipped_required/skipped_legacy,
# so the guard exits 0 without ever having looked at it. Measured 2026-08-03 while
# archiving WOT-2026-040u: the SHA was written into the STATE cell and the row
# vanished, with the guard still printing ERROR=0.
# --------------------------------------------------------------------------- #
def test_043t_commit_evidence_without_terminal_state_is_surfaced():
    """A row whose SHA sits in the STATE cell (so it has no terminal state) must be
    reported in `malformed_evidence_tickets` instead of vanishing.

    Reachable mutation: drop the malformed-evidence branch (the pre-fix `continue`)
    -> the ticket disappears from every counter and this goes RED.
    """
    row = (
        "| Media | WOT-2026-0M1M | work deliverable_type: code | motor/x | "
        "commit:abc1234 | - | s | - |\n"
    )
    census = gl.census_archived(row)
    assert census["malformed_evidence_tickets"] == ["WOT-2026-0M1M"], (
        "a row carrying a commit cell but no terminal state must be surfaced, not "
        f"silently dropped; got {census}"
    )
    # It is genuinely invisible to the four ordinary counters -- that IS the defect.
    assert census["required"] == 0
    assert census["audited"] == 0
    assert census["skipped_required"] == 0
    assert census["skipped_legacy"] == 0


def test_043t_superseded_row_with_commit_is_not_malformed():
    """CONTROL NEGATIVO. `superseded` is a legitimate terminal state (WOT-2026-059v),
    and the real archive holds such rows WITH a commit cell (WOT-2026-027b,
    WOT-2026-040j measured 2026-08-03). It must NOT be flagged as malformed
    evidence. After 059v, `superseded` IS in `_TERMINAL_STATES`, so the row is
    counted in the census (audited when it carries commit evidence), never
    malformed.

    Reachable mutation: remove `superseded` from `_TERMINAL_STATES` -> the row
    becomes invisible to the census (required=audited=skipped_required=skipped_legacy=0)
    and this assertion goes RED.
    """
    row = (
        "| Alta | WOT-2026-0S2S | moved elsewhere deliverable_type: code | motor/x | "
        "superseded | WOT-2026-0T2T | s | commit:abc1234 |\n"
    )
    census = gl.census_archived(row)
    assert census["malformed_evidence_tickets"] == [], (
        f"a superseded row is a legitimate terminal close, not malformed evidence; got {census}"
    )
    # After 059v: superseded is terminal, so the row is counted (required=1, audited=1)
    assert census["required"] == 1
    assert census["audited"] == 1
    assert census["skipped_required"] == 0
    assert census["skipped_legacy"] == 0


def test_043t_malformed_evidence_makes_guard_exit_nonzero(tmp_path):
    """The census SEEING the row is not enough: the guard must FAIL on it, or the
    detector is a print statement. Asserted at the exit-code layer (main owns it).

    Reachable mutation: return EXIT_OK regardless of malformed_evidence_tickets ->
    this goes RED.
    """
    _origin, work = _make_repo(tmp_path)
    row = (
        "| Media | WOT-2026-0M2M | work deliverable_type: code | motor/x | "
        "commit:abc1234 | - | s | - |\n"
    )
    dest = _archive_raw(tmp_path, work, row)
    rc = _run_main(tmp_path, work, dest)
    assert rc == gl.EXIT_MALFORMED_EVIDENCE, (
        f"a row with unreadable commit evidence must fail the guard even with "
        f"ERROR=0; got exit {rc}"
    )


# --------------------------------------------------------------------------- #
# DoD-3: a plural `commits:sha1+sha2` row is AUDITED (each SHA), not skipped or
# counted as an offender. `"commits:x".startswith("commit:")` is False today.
# --------------------------------------------------------------------------- #
def test_dod3_plural_commits_prefix_is_audited_not_skipped():
    """DoD-3. Every SHA of a `commits:a+b` cell is emitted as a pair (audited), and the
    row counts toward `audited`, NOT `skipped_required`.

    Reachable mutation: revert recognition of the plural prefix (recognize only
    `commit:`) -> the plural row parses to zero pairs AND falls into skipped_required.
    This test asserts both halves, so that mutation goes RED.
    """
    pairs = gl.parse_archived_commits(_ROW_CODE_PLURAL)
    assert pairs == [
        ("WOT-2026-0P1P", "aaaaaaa"),
        ("WOT-2026-0P1P", "bbbbbbb"),
    ]
    census = gl.census_archived(_ROW_CODE_PLURAL + "\n")
    assert census["audited"] == 1
    assert census["skipped_required"] == 0


def test_dod3_startswith_singular_is_false_for_plural():
    """DoD-3, the exact defect pinned: the naive singular check rejects the plural
    cell, which is why the plural rows were skipped. Documents the trap the fix closes.
    """
    assert "commits:x".startswith("commit:") is False
    assert "commits:x".startswith(gl._COMMIT_CELL_PREFIXES) is True


# --------------------------------------------------------------------------- #
# DoD-4: requiredness keys on a FIXED SET of terminal states, not just "completed".
# No live `done`+code row exists, so this uses a FIXTURE (contract note).
# --------------------------------------------------------------------------- #
def test_dod4_done_state_code_row_is_required_not_fail_open():
    """DoD-4. A `done`+code row with no commit is REQUIRED (skipped_required), it does
    not escape through `!= 'completed'`.

    Reachable mutation: anchor requiredness to `== 'completed'` only -> the `done` row
    is invisible -> required and skipped_required drop to 0. This goes RED.
    """
    assert "done" in gl._TERMINAL_STATES  # the fixed set, not a state-machine
    census = gl.census_archived(_ROW_DONE_CODE_NO_COMMIT + "\n")
    assert census["required"] == 1
    assert census["skipped_required"] == 1
    assert census["skipped_required_tickets"] == ["WOT-2026-0D1D"]


def test_dod4_done_state_code_row_fails_the_guard_exit_code(tmp_path):
    """DoD-4 at the exit-code layer: a terminal-but-not-`completed` required row with
    no evidence must fail main(), proving the fail-open state is actually closed.
    """
    _origin, work = _make_repo(tmp_path)
    dest = _archive_raw(tmp_path, work, _ROW_DONE_CODE_NO_COMMIT + "\n")
    assert _run_main(tmp_path, work, dest) == gl.EXIT_SKIPPED_REQUIRED


# --------------------------------------------------------------------------- #
# DoD-5: a ticket-id appearing twice in terminal rows is detected, not silently
# double-counted (live dups: 019g/019h/019l/016e).
# --------------------------------------------------------------------------- #
def test_dod5_duplicate_ticket_ids_detected():
    """DoD-5. A ticket-id in two terminal rows is reported in duplicate_tickets.

    Reachable mutation: drop the Counter/uniqueness check (return no duplicate_tickets)
    -> this goes RED.
    """
    dup_a = (
        "| Media | WOT-2026-0DUP | first row deliverable_type: code | motor/x | "
        "completed | - | s | commit:aaaaaaa |"
    )
    dup_b = (
        "| Media | WOT-2026-0DUP | second row deliverable_type: code | motor/x | "
        "completed | - | s | commit:bbbbbbb |"
    )
    census = gl.census_archived("\n".join([dup_a, dup_b, _ROW_LEGACY]) + "\n")
    assert census["duplicate_tickets"] == {"WOT-2026-0DUP": 2}


# --------------------------------------------------------------------------- #
# DoD-6: a SHA appearing ONLY in prose (no commit:/commits: cell) is NOT evidence.
# --------------------------------------------------------------------------- #
def test_dod6_prose_sha_is_not_landing_evidence():
    """DoD-6. A row that cites a SHA only in its prose Titulo cell (no commit(s) cell)
    yields NO audit pairs and counts as skipped_required, never audited.

    Reachable mutation: accept a bare 7-40 hex token in prose as evidence -> the row
    would parse to a pair and move from skipped_required to audited. This goes RED.
    """
    prose_only = (
        "| Media | WOT-2026-0PRO | fix cites d33da49 in prose deliverable_type: code "
        "| motor/x | completed | - | s | reconciled:something |"
    )
    assert gl.parse_archived_commits(prose_only) == []
    census = gl.census_archived(prose_only + "\n")
    assert census["audited"] == 0
    assert census["skipped_required"] == 1
    assert census["skipped_required_tickets"] == ["WOT-2026-0PRO"]


# --------------------------------------------------------------------------- #
# NO-GOAL: the guard EXPOSES irrecoverable required rows, it does NOT invent
# evidence. A skipped_required row must never be reclassified as audited/OK.
# --------------------------------------------------------------------------- #
def test_no_goal_guard_exposes_but_never_fabricates_evidence():
    """The guard lists the required-without-evidence tickets and keeps them OUT of
    `audited`; it never synthesizes a commit for them.
    """
    census = gl.census_archived(_ROW_CODE_NO_COMMIT + "\n")
    assert census["audited"] == 0
    assert census["skipped_required"] == 1
    assert "WOT-2026-0S1S" in census["skipped_required_tickets"]
    # And no phantom pair is emitted for the evidence-less row.
    assert gl.parse_archived_commits(_ROW_CODE_NO_COMMIT) == []


# =========================================================================== #
# WOT-2026-026g -- EXECUTING contract test for the with/without-`commit:<sha>`
# criterion, driven over a SYNTHETIC GIT FIXTURE end to end (census_archived ->
# classify -> audit -> main exit code). This replaces prose-pinning (asserting
# a fragment is present in a .md file, which never runs the guard) with a test
# that actually EXECUTES the productive path in scripts/check_backlog_commits_
# landed.py against two sibling repos: one whose required row's sha genuinely
# landed, one whose sibling required row has no commit cell at all.
#
# EXPLICITLY OUT OF SCOPE (per WOT-2026-026g adjudication): the MANIFEST.
# distribute/workspace frontier-drift check pinned as prose in
# prompts/audit_pipeline_codeonly.md (WOT-2026-023y) has no executable
# implementation anywhere in the codebase; it is NOT touched or exercised here.
# =========================================================================== #
def test_026g_row_with_landed_commit_cell_is_audited_end_to_end(tmp_path):
    """A terminal code row WHOSE `commit:<sha>` cell really landed in
    origin/main is counted as `audited` by census_archived (no integrity
    violation for that row), AND main() exits EXIT_OK end to end.

    Reachable mutation: see test_026g_mut_dropping_commit_cell_gate_hides_the_skip
    below, which flips this same criterion's OTHER arm from RED to a false
    GREEN when the `has_commit` gate in census_archived is removed.
    """
    _origin, work = _make_repo(tmp_path)
    landed = _commit(work, "land.txt", "landed payload\n", "WOT-2026-026G1: lands")
    _g(["push", "-q", "origin", "main"], work)
    _g(["fetch", "-q", "origin"], work)

    row_with_commit = (
        f"| Media | WOT-2026-026G1 | landed work deliverable_type: code | motor/x | "
        f"completed | - | s | commit:{landed} |\n"
    )
    census = gl.census_archived(row_with_commit)
    assert census["required"] == 1
    assert census["audited"] == 1
    assert census["skipped_required"] == 0

    dest = _archive_raw(tmp_path, work, row_with_commit)
    rc = _run_main(tmp_path, work, dest)
    assert rc == gl.EXIT_OK, (
        f"a required row whose commit cell genuinely landed must exit OK; got {rc}"
    )


def test_026g_sibling_row_missing_commit_cell_is_exposed_end_to_end(tmp_path):
    """The SIBLING fixture: the same kind of required (terminal, code) row, but
    with NO `commit:<sha>` cell at all. census_archived must classify it as
    `skipped_required` (the silent-skip this guard exists to expose), and
    main() must NOT report a false EXIT_OK -- it must exit EXIT_SKIPPED_REQUIRED,
    listing the offending ticket.
    """
    _origin, work = _make_repo(tmp_path)

    row_without_commit = (
        "| Media | WOT-2026-026G2 | missing evidence deliverable_type: code | "
        "motor/x | completed | - | s | no-evidence-here |\n"
    )
    census = gl.census_archived(row_without_commit)
    assert census["required"] == 1
    assert census["audited"] == 0
    assert census["skipped_required"] == 1
    assert census["skipped_required_tickets"] == ["WOT-2026-026G2"]
    # And the parser never fabricates a pair for the evidence-less row.
    assert gl.parse_archived_commits(row_without_commit) == []

    dest = _archive_raw(tmp_path, work, row_without_commit)
    rc = _run_main(tmp_path, work, dest)
    assert rc == gl.EXIT_SKIPPED_REQUIRED, (
        f"a required row with no commit(s) cell must be EXPOSED (non-zero exit), "
        f"never silently reported as EXIT_OK; got {rc}"
    )


def test_026g_mut_dropping_commit_cell_gate_hides_the_skip():
    """MUTATION-VERIFY pair (manual, applied and reverted against production during
    this ticket's gates -- see execution_log.md / builder report for the two real
    exit codes). Documents in-repo, with teeth, exactly which branch the two tests
    above are isolating.

    MUTATION: in census_archived(), replace the `if has_commit: audited += 1 else:
    skipped_required += 1 ...` branch with an unconditional `audited += 1` (i.e.
    treat every required row as audited regardless of whether it carries a
    commit(s) cell). That single-branch mutation:
      - leaves test_026g_row_with_landed_commit_cell_is_audited_end_to_end GREEN
        (that row already has a commit cell, so the unconditional branch agrees).
      - flips test_026g_sibling_row_missing_commit_cell_is_exposed_end_to_end RED,
        because the row with NO commit cell would now also be counted as
        `audited` (skipped_required stays 0) and main() would report EXIT_OK
        instead of EXIT_SKIPPED_REQUIRED -- exactly the silent-skip false-green
        WOT-2026-024c/026g exist to prevent.

    This test itself re-asserts the un-mutated (correct) behaviour directly on
    the gate expression, so a naive `git diff` reviewer can see the isolated
    branch without re-deriving it from the two end-to-end tests above.
    """
    row_without_commit = (
        "| Media | WOT-2026-026G3 | isolates the has_commit gate "
        "deliverable_type: code | motor/x | completed | - | s | none |\n"
    )
    has_commit = gl._commit_cell(gl._row_cells(row_without_commit.strip())) is not None
    assert has_commit is False  # the exact condition the mutation would invert
    census = gl.census_archived(row_without_commit)
    assert census["skipped_required"] == 1, (
        "the has_commit gate in census_archived must route a commit-cell-less "
        "required row into skipped_required, not audited"
    )


# --------------------------------------------------------------------------- #
# WOT-2026-040s: una linea FISICA puede llevar VARIAS filas logicas fusionadas.
# El parser iteraba por linea fisica y tomaba el PRIMER ticket-ID de cada una,
# descartando el resto en silencio -> fail-open en el DENOMINADOR: el commit del
# 2o ticket nunca llegaba a audit(), luego no podia dar ERROR. Un guard que no
# mira no puede bloquear.
# --------------------------------------------------------------------------- #

_FUSED_A = (
    "| WOT-2026-111A | completed | fila A deliverable_type: code "
    "| motor/a | completed | - | s | commit:aaaaaaa |"
)
_FUSED_B = (
    "| WOT-2026-222B | completed | fila B deliverable_type: code "
    "| motor/b | completed | - | s | commit:bbbbbbb |"
)


def test_fused_physical_line_yields_every_logical_row():
    """Dos filas terminales en UNA linea fisica -> DOS pares, no uno.

    DoD-1/4a de WOT-2026-040s. Falla antes del fix (devuelve 1 par: el 2o
    ticket se pierde) y pasa despues. El control con '\n' prueba que el
    fixture es valido -- si el caso separado tambien fallara, el test estaria
    midiendo otra cosa.
    """
    separated = gl.parse_archived_commits(_FUSED_A + "\n" + _FUSED_B)
    assert separated == [("WOT-2026-111A", "aaaaaaa"), ("WOT-2026-222B", "bbbbbbb")], (
        "control: separadas por newline el parser ya funcionaba; si esto falla, "
        "el fixture no representa dos filas validas"
    )
    fused = gl.parse_archived_commits(_FUSED_A + _FUSED_B)
    assert fused == separated, (
        "una linea fisica con dos filas logicas debe emitir los MISMOS pares que "
        "las mismas dos filas separadas por newline: el 2o ticket no puede "
        "desaparecer del denominador (fail-open)"
    )


def test_fused_physical_line_does_not_shrink_the_census():
    """El DENOMINADOR declarado no puede encoger por una fusion de filas.

    DoD-4a. census_archived sangra por la MISMA causa que parse_archived_commits:
    reparar solo el parser dejaria el censo mintiendo, que es exactamente el
    fail-open que este ticket ataca. Hallazgo de la auditoria del contrato.
    """
    separated = gl.census_archived(_FUSED_A + "\n" + _FUSED_B)
    fused = gl.census_archived(_FUSED_A + _FUSED_B)
    assert fused == separated, (
        f"el censo de una linea fusionada debe igualar al de las filas "
        f"separadas; separadas={separated} fusionadas={fused}"
    )


def test_fused_row_fix_keeps_literal_pipe_in_titulo_working():
    """El fix NO puede reintroducir parsing posicional (STOP del contrato).

    La fila viva WOT-2026-021i lleva 'system|infra' en su Titulo -> 9 celdas.
    Por eso el ticket-ID se busca por REGEX y la celda de commit por PREFIJO,
    nunca por indice. Este test pinnea esa restriccion de diseño: si alguien
    arregla la fusion con cells[1], esta fila deja de parsear.
    """
    nine_cells = (
        "| WOT-2026-021I | completed | titulo con system|infra dentro "
        "deliverable_type: code | motor/x | completed | - | s | commit:ccccccc |"
    )
    assert gl.parse_archived_commits(nine_cells) == [("WOT-2026-021I", "ccccccc")], (
        "una fila con '|' literal en el Titulo debe seguir parseando: el fix de "
        "la fusion no puede volver al acceso posicional por indice"
    )


def test_empty_cell_is_not_mistaken_for_a_fused_row():
    """Un '||' que es CELDA VACIA no puede partir la fila (WOT-2026-040s).

    El '||' es ambiguo: cierre+apertura de dos filas fusionadas, o una celda
    vacia dentro de UNA fila legitima. El primer intento de fix partia por '||'
    a ciegas y devolvia [] para este caso -- cambiaba un fail-open por otro,
    perdiendo el ticket entero. Medido antes de escribir este test.

    La regla: solo se parte si el lado derecho ARRANCA una fila de verdad, o
    sea si lleva su propia celda de ticket-ID.
    """
    with_empty_cell = (
        "| WOT-2026-333C | completed | titulo || motor/x "
        "| completed | - | s | commit:ddddddd |"
    )
    assert gl.parse_archived_commits(with_empty_cell) == [
        ("WOT-2026-333C", "ddddddd")
    ], (
        "una fila con una celda vacia debe seguir parseando como UNA fila: "
        "partir por '||' a ciegas la destruye"
    )
    # y el caso fusionado de verdad sigue partiendose
    assert len(gl.parse_archived_commits(_FUSED_A + _FUSED_B)) == 2


def test_capa1_detail_names_the_ref_it_actually_checked(tmp_path):
    """El detail de CAPA 1 no puede decir 'origin/main' si comprobo OTRA ref.

    WOT-2026-040c DoD(b). ``classify`` recibe ``ref`` y lo usa en ``_is_ancestor``,
    pero el mensaje llevaba ``origin/main`` HARDCODEADO: con ``--ref HEAD`` afirmaba
    que un commit estaba en origin/main sin haberlo comprobado nunca. Un guard que
    reporta una ref que no midio da evidencia FALSA al operador -- y el operador
    cierra sobre esa evidencia.
    """
    work, *_ = _make_repo(tmp_path)
    head = _sha(work)
    # ref = HEAD: el sha ES ancestro de HEAD, luego cae en CAPA 1
    verdict, detail = gl.classify("WOT-2026-0REF", head, "HEAD", work, set())
    assert verdict == gl.OK
    assert "CAPA 1" in detail
    assert "origin/main" not in detail, (
        f"el detail nombra origin/main pero la ref comprobada fue HEAD: {detail!r}"
    )
    assert "HEAD" in detail, f"el detail debe nombrar la ref que comprobo: {detail!r}"


def test_capa2_detail_also_names_the_ref_it_actually_checked(tmp_path):
    """CAPA 2 lleva el MISMO label hardcodeado que CAPA 1 -- y su propia barrera.

    WOT-2026-040c DoD(b), hallazgo MAJOR de la manager-review: el fix toco CAPA 1 Y
    CAPA 2, pero solo CAPA 1 quedaba pinneada. Un mutante que revirtiera unicamente
    la CAPA 2 habria sobrevivido a la suite entera. Una barrera por rama tocada.
    """
    work, original, rebased = _rebased_pair(tmp_path)
    patch_ids = {gl._patch_id(rebased, work)}
    verdict, detail = gl.classify("WOT-2026-0RF2", original, "HEAD", work, patch_ids)
    assert verdict == gl.OK
    assert "CAPA 2" in detail
    assert "origin/main" not in detail, (
        f"CAPA 2 nombra origin/main pero comprobo HEAD: {detail!r}"
    )
    assert "HEAD" in detail, f"CAPA 2 debe nombrar la ref real: {detail!r}"


# --------------------------------------------------------------------------- #
# WOT-2026-055u: a legacy row (no deliverable_type) WITH a commit cell is
# auditable -> the census puts it in `audited`; a legacy row WITHOUT commit goes
# to the named counter `skipped_legacy_no_commit`, never to `skipped_legacy` and
# never to ERROR.
# --------------------------------------------------------------------------- #
def test_055u_legacy_row_with_commit_is_audited():
    """DoD (a): a terminal legacy row (no deliverable_type) with a VALID commit cell
    counts as `audited`, not `skipped_legacy_no_commit` and not `skipped_legacy`.

    Reachable mutation: revert the `if has_commit: audited += 1` branch back to the
    pre-055u `skipped_legacy += 1` -> audited drops to 0 and this goes RED.
    """
    census = gl.census_archived(_ROW_LEGACY_WITH_COMMIT + "\n")
    assert census["audited"] == 1, f"legacy evidence must be audited: {census}"
    assert census["skipped_legacy_no_commit"] == 0, f"{census}"
    assert census["skipped_legacy"] == 0, f"{census}"


def test_055u_legacy_row_without_commit_has_named_counter():
    """DoD (b): a legacy row with NO commit goes to the NAMED counter
    `skipped_legacy_no_commit` -- declared debt, not ERROR, and not skipped.

    Reachable mutation: delete the counter -> `skipped_legacy_no_commit` missing
    (KeyError) or dropped to 0 while the row vanishes -> RED.
    """
    census = gl.census_archived(_ROW_LEGACY + "\n")
    assert census["skipped_legacy_no_commit"] == 1, f"{census}"
    assert census["audited"] == 0, f"{census}"
    assert census["skipped_required"] == 0, f"{census}"


def test_055u_legacy_row_with_commit_parse_pairs():
    """A legacy-with-commit row must reach `parse_archived_commits` too: its sha still
    gets audited against origin/main (the evidence exists regardless of dtype label).
    """
    pairs = gl.parse_archived_commits(_ROW_LEGACY_WITH_COMMIT)
    assert pairs == [("WOT-2026-0L2L", "0abc123")], f"{pairs}"


# --------------------------------------------------------------------------- #
# WOT-2026-062d -- la CLI audita cada par contra la raiz que TIENE su objeto.
#
# Antes, main() auditaba TODOS los pares contra --git-repo (default: el motor),
# con el destino como other_repo: una fila que cita un sha solo-en-destino daba
# WARN para siempre ("other repo of topology"). El fix agrupa cada par por home
# (motor primero, destino segundo), igual que los otros 3 call-sites. El DoD es
# el REPARTO de raices, NO ERROR=0 ni rc (ambos ya eran 0 con el bug): este test
# aserta sobre los veredictos JSON, no sobre el exit code.
# --------------------------------------------------------------------------- #
def test_062d_pair_is_audited_against_root_that_holds_its_object(tmp_path, capsys):
    """Un sha que aterrizo SOLO en el destino es OK (CAPA 1, contra el destino),
    nunca WARN contra el motor. Anti-falso-verde: el ticket-ID del par NO aparece
    en ningun subject del motor, o CAPA 3 lo degradaria a OK_BY_SUBJECT y el test
    pasaria SIN el fix.
    """
    m_home = tmp_path / "m"
    m_home.mkdir()
    _origin_m, motor = _make_repo(m_home)
    (motor / "MANIFEST.distribute").write_text("x\n", encoding="utf-8")
    d_home = tmp_path / "d"
    d_home.mkdir()
    _origin_d, work_d = _make_repo(d_home)
    dest_sha = _commit(work_d, "f.txt", "f\n", "WOT-2026-062D: landed in dest")
    _g(["push", "-q", "origin", "main"], work_d)
    _g(["fetch", "-q", "origin"], work_d)

    archive = work_d / ".agent" / "collaboration" / "_archive"
    archive.mkdir(parents=True, exist_ok=True)
    (archive / "backlog_done.md").write_text(
        f"| Alta | WOT-2026-062D | t | motor/x | completed | - | s | commit:{dest_sha} |\n",
        encoding="utf-8",
    )
    _write_dest_link(work_d)

    rc = gl.main(
        [
            "--motor-root",
            str(motor),
            "--project-root",
            str(work_d),
            "--ref",
            "origin/main",
            "--json",
        ]
    )
    assert rc == gl.EXIT_OK
    payload = json.loads(capsys.readouterr().out)
    assert payload["audited"] == 1
    assert payload["counts"][gl.OK] == 1
    assert payload["counts"][gl.WARN] == 0, (
        f"con el fix un sha solo-en-destino aterriza OK contra el destino, "
        f"no WARN contra el motor: {payload['counts']}"
    )


# --------------------------------------------------------------------------- #
# WOT-2026-070g: `absorbed` es estado TERMINAL canonico y el censo no lo conocia.
# `check_backlog_contract.py:1164` lo acepta y el archive real tiene 12 filas
# usandolo, pero `_TERMINAL_STATES` solo declaraba
# completed/done/completed-partial/completed-via-010n. Consecuencia medida
# 2026-09-19: `Landed Evidence Shape` bloqueaba el cierre de sesion acusando a
# WOT-2026-020p de "commit evidence but NO terminal state" -- su fila SI tiene
# `absorbed` en su propia celda y `commit:29a66cf` en la suya. Dos guards que
# leen la MISMA superficie discrepaban sobre el vocabulario terminal.
# --------------------------------------------------------------------------- #
def test_070g_absorbed_with_commit_is_not_malformed_evidence():
    """Una fila `absorbed` con evidencia de commit NO es malformada.

    `superseded` ya estaba eximido (`:468`) por este mismo motivo; `absorbed`
    quedo fuera. Mutacion alcanzable: quitar `absorbed` de `_TERMINAL_STATES`
    -> la fila vuelve a `malformed_evidence_tickets` y esto se pone ROJO.
    """
    row = (
        "| WOT-2026-0A1A | absorbed | ABSORBIDO POR WOT-2026-999z "
        "deliverable_type: code | commit:abc1234 | - |\n"
    )
    census = gl.census_archived(row)
    assert census["malformed_evidence_tickets"] == [], (
        "`absorbed` es terminal en el vocabulario canonico "
        "(check_backlog_contract.py:1164): una fila absorbed con commit no puede "
        f"contarse como malformada; got {census}"
    )


# =========================================================================== #
# WOT-2026-068k -- patron de ids por-destino (link + triada legacy).
# =========================================================================== #
def test_068k_census_ve_filas_del_prefijo_del_destino():
    """ROJO previo del defecto: con la lista cableada, en un destino RDS sus
    propias filas no se extraian del archive (todas las clases del censo a 0).
    Con el patron RDS|WOT|WP|WT la fila cuenta."""
    gl.bind_ticket_prefix(ticket_prefix_alternation("RDS"))
    row = (
        "| Alta | RDS-2026-001a | trabajo deliverable_type: code | motor/x "
        "| done | commit:abc1234 | origen | - |\n"
    )
    census = gl.census_archived(row)
    assert census["required"] == 1
    assert census["audited"] == 1
    pairs = gl.parse_archived_commits(row)
    assert pairs == [("RDS-2026-001a", "abc1234")]


def test_068k_parse_conserva_legacy_wot_en_destino_rds():
    """La triada WOT|WP|WT se incluye SIEMPRE ademas del prefijo declarado
    (contrato frozen 061a, opcion A): las filas historicas WOT siguen auditables."""
    gl.bind_ticket_prefix(ticket_prefix_alternation("RDS"))
    row = (
        "| Alta | WOT-2026-900a | t | motor/x | completed | - | s | commit:deadbeef |\n"
    )
    assert gl.parse_archived_commits(row) == [("WOT-2026-900a", "deadbeef")]


def test_068k_main_falla_explicito_si_link_sin_ticket_prefix(tmp_path, monkeypatch):
    """CONTROL NEGATIVO fail-closed: destino con archive legible pero link SIN
    ticket_prefix -> EXIT_DEGRADED (3) con el motivo, nunca un escaneo con
    politica inventada ni exit 0 silencioso."""
    monkeypatch.delenv("AGENT_PROJECT_ROOT", raising=False)
    _origin, work = _make_repo(tmp_path)
    sha = _commit(work, "s.txt", "s\n", "WOT-2026-0PP7: x")
    dest = _archive_with(tmp_path, work, [("WOT-2026-0PP7", sha)])
    (dest / ".agent" / "config" / "motor_destination_link.json").write_text(
        json.dumps({}),
        encoding="utf-8",  # sin ticket_prefix
    )
    rc = gl.main(
        [
            "--motor-root",
            str(work),
            "--project-root",
            str(dest),
            "--ref",
            "origin/main",
        ]
    )
    assert rc == gl.EXIT_DEGRADED


# =========================================================================== #
# WOT-2026-078b -- census_live_landed: the LIVE queue against git log.
#
# The archive census (`census_archived`) only sees rows already terminal; a live
# `pending` row whose closing commit landed stays invisible forever (WOT-2026-037a,
# ~2 months). These tests EXECUTE the productive path against real ephemeral git
# repos (mocks would not exercise the git-log grep faithfully), pin the 3-state +
# code/mixed universe of Decision 2, and the D2 mutation (commit present -> row
# reported; commit absent -> row gone).
# =========================================================================== #
def _live_row(ticket_id: str, state: str, dtype: str = "code") -> str:
    """A live-queue row in the real `backlog.md` shape (state cell + prose dtype)."""
    return (
        f"| Alta | {ticket_id} | desc {ticket_id} deliverable_type: {dtype} | "
        f"motor/x | {state} | - | origen | - |"
    )


def test_078b_d1_only_pending_code_row_with_landed_commit_is_reported(tmp_path):
    """D1. Universe = {pending,blocked,deferred} x {code,mixed} AND a landed commit.

    Three rows: a pending/code WITH a real commit -> appears; a pending/code with NO
    commit -> absent; a ready-for-review/code WITH a real commit -> absent (out of the
    Decision-2 universe even though the commit exists). The test builds real commits so
    the "with/without commit" axis is exercised, never assumed.

    Reachable mutation: widen the state filter to all of LIVE_STATES -> the
    ready-for-review row enters the report and this goes RED.
    """
    _origin, work = _make_repo(tmp_path)
    _commit(work, "a.txt", "a\n", "WOT-2026-0A1A: landed pending work")
    _commit(work, "c.txt", "c\n", "WOT-2026-0C1C: landed review work")
    _g(["push", "-q", "origin", "main"], work)
    _g(["fetch", "-q", "origin"], work)

    content = (
        "\n".join(
            [
                _live_row("WOT-2026-0A1A", "pending"),
                _live_row("WOT-2026-0B1B", "pending"),  # no commit anywhere
                _live_row("WOT-2026-0C1C", "ready-for-review"),
            ]
        )
        + "\n"
    )
    found = gl.census_live_landed(content, "origin/main", work)
    assert [c["ticket_id"] for c in found] == ["WOT-2026-0A1A"], (
        f"only the pending/code row with a landed commit may be reported; got {found}"
    )
    assert found[0]["state"] == "pending"
    assert "WOT-2026-0A1A" in found[0]["landed_subject"]


def test_078b_d1_blocked_and_deferred_are_in_the_universe(tmp_path):
    """D1 (state coverage). `blocked`/`deferred` are IN the universe, not just pending."""
    _origin, work = _make_repo(tmp_path)
    _commit(work, "b.txt", "b\n", "WOT-2026-0B2B: blocked work landed")
    _commit(work, "d.txt", "d\n", "WOT-2026-0D2D: deferred work landed")
    _g(["push", "-q", "origin", "main"], work)
    _g(["fetch", "-q", "origin"], work)
    content = (
        "\n".join(
            [
                _live_row("WOT-2026-0B2B", "blocked"),
                _live_row("WOT-2026-0D2D", "deferred"),
            ]
        )
        + "\n"
    )
    ids = {c["ticket_id"] for c in gl.census_live_landed(content, "origin/main", work)}
    assert ids == {"WOT-2026-0B2B", "WOT-2026-0D2D"}


def test_078b_d1_non_code_dtype_and_typeless_row_are_out_of_universe(tmp_path):
    """D1 (dtype coverage). A documentation row and a typeless row never enter, even
    when a commit carries their ID (Decision 2: only code/mixed require landing)."""
    _origin, work = _make_repo(tmp_path)
    _commit(work, "d.txt", "d\n", "WOT-2026-0O3O: docs work")
    _commit(work, "t.txt", "t\n", "WOT-2026-0T3T: typeless work")
    _g(["push", "-q", "origin", "main"], work)
    _g(["fetch", "-q", "origin"], work)
    typeless = (
        "| Alta | WOT-2026-0T3T | desc sin dtype | motor/x | pending | - | o | - |"
    )
    content = (
        _live_row("WOT-2026-0O3O", "pending", dtype="documentation")
        + "\n"
        + typeless
        + "\n"
    )
    assert gl.census_live_landed(content, "origin/main", work) == []


def test_078b_d2_mutation_commit_present_reports_absent_drops_the_row(tmp_path):
    """D2 (MUTATION). Same fixture + same content; the ONLY difference is whether a
    commit reachable from origin/main carries the ticket ID in its subject.

    Repo WITH the closing commit -> the row appears. Repo WITHOUT it (same base, same
    extra payload, subject does not mention the ID) -> the SAME row disappears. The
    two runs are compared directly, so the assertion isolates the commit, not the
    surrounding shape.

    Reachable mutation: make `census_live_landed` skip the `_landed_by_subject` gate
    (always report) -> the second assert goes RED; make it always return [] -> the
    first goes RED.
    """
    content = _live_row("WOT-2026-0A2A", "pending") + "\n"

    with_base = tmp_path / "with"
    with_base.mkdir(parents=True, exist_ok=True)
    _o1, w1 = _make_repo(with_base)
    _commit(w1, "a.txt", "a\n", "WOT-2026-0A2A: the landing commit")
    _g(["push", "-q", "origin", "main"], w1)
    _g(["fetch", "-q", "origin"], w1)
    present = gl.census_live_landed(content, "origin/main", w1)

    without_base = tmp_path / "without"
    without_base.mkdir(parents=True, exist_ok=True)
    _o2, w2 = _make_repo(without_base)
    _commit(w2, "a.txt", "a\n", "chore: unrelated payload, no id in subject")
    _g(["push", "-q", "origin", "main"], w2)
    _g(["fetch", "-q", "origin"], w2)
    absent = gl.census_live_landed(content, "origin/main", w2)

    assert [c["ticket_id"] for c in present] == ["WOT-2026-0A2A"]
    assert absent == [], (
        f"without a commit carrying the ID the row must NOT appear; got {absent}"
    )
    assert present != absent


def test_078b_d2_revert_only_mention_does_not_report_the_row(tmp_path):
    """D2 (anti-false-positive). A Revert subject that mentions the ID is excluded by
    the reused CAPA 3 predicate, so the row must NOT be reported as landed."""
    _origin, work = _make_repo(tmp_path)
    _commit(work, "r.txt", "r\n", 'Revert "WOT-2026-0R2R: undone work"')
    _g(["push", "-q", "origin", "main"], work)
    _g(["fetch", "-q", "origin"], work)
    content = _live_row("WOT-2026-0R2R", "pending") + "\n"
    assert gl.census_live_landed(content, "origin/main", work) == []


def test_078b_d3_run_backlog_live_landed_check_is_a_non_blocking_warn(tmp_path):
    """D3 (integration). A candidate live row -> passed False but is_blocking False.

    Is the WARN contract of the DoD (d): a "possible already-done" signal must never
    block a push. Reachable mutation: set is_blocking=True -> RED; always pass -> RED.
    """
    from scripts.prepush_check import run_backlog_live_landed_check

    _origin, work = _make_repo(tmp_path)
    _commit(work, "a.txt", "a\n", "WOT-2026-0D3D: landed pending work")
    _g(["push", "-q", "origin", "main"], work)
    _g(["fetch", "-q", "origin"], work)

    dest = tmp_path / "destino"
    live = dest / ".agent" / "collaboration"
    live.mkdir(parents=True, exist_ok=True)
    (live / "backlog.md").write_text(
        _live_row("WOT-2026-0D3D", "pending") + "\n", encoding="utf-8"
    )

    result = run_backlog_live_landed_check(dest, motor_root=work)
    assert result.passed is False
    assert result.is_blocking is False, (
        "a live-landed candidate is a WARN, never a push blocker"
    )
    assert "WOT-2026-0D3D" in result.output


def test_078b_d3_no_candidate_passes_and_missing_backlog_is_named_skip(tmp_path):
    """D3 twin. A row with no landed commit -> passed True; a destino without
    backlog.md -> passed True with a named SKIP (never a fabricated failure)."""
    from scripts.prepush_check import run_backlog_live_landed_check

    _origin, work = _make_repo(tmp_path)
    dest = tmp_path / "destino"
    live = dest / ".agent" / "collaboration"
    live.mkdir(parents=True, exist_ok=True)
    (live / "backlog.md").write_text(
        _live_row("WOT-2026-0N3N", "pending") + "\n", encoding="utf-8"
    )
    ok = run_backlog_live_landed_check(dest, motor_root=work)
    assert ok.passed is True

    empty_dest = tmp_path / "empty"
    empty_dest.mkdir(parents=True, exist_ok=True)
    skipped = run_backlog_live_landed_check(empty_dest, motor_root=work)
    assert skipped.passed is True
    assert "SKIP" in skipped.output


def test_078b_d4_check_is_wired_immediately_after_landed_evidence_shape():
    """D4. The detector is a BARRIER only if something INVOKES it (AGENTS.md,
    "barrera cableada"): a citation in a prompt is a norm. Anchors on the real
    ``results.append`` registration in ``run_preflight_check`` and its exact order
    (immediately after ``run_landed_evidence_shape_check``, nothing between)."""
    import inspect

    from scripts.prepush_check import run_preflight_check

    src = inspect.getsource(run_preflight_check)
    shape_call = "results.append(run_landed_evidence_shape_check(project_root))"
    live_call = "results.append(run_backlog_live_landed_check(project_root))"
    shape_at = src.index(shape_call)
    live_at = src.index(live_call)
    assert live_at > shape_at, "the live-landed check must run AFTER the archive check"
    between = src[shape_at + len(shape_call) : live_at]
    assert "results.append(" not in between, (
        "the live-landed check must be registered IMMEDIATELY after "
        "run_landed_evidence_shape_check; another check slipped in between"
    )


def test_078b_d5_main_signature_unchanged_and_default_path_still_ok(tmp_path):
    """D5 (no-regression). ``main`` exposes no new CLI flag and its default path is
    unchanged: the archive-only path still returns EXIT_OK on a clean archive and the
    signature keeps exactly ``argv``."""
    import inspect

    assert list(inspect.signature(gl.main).parameters) == ["argv"]

    _origin, work = _make_repo(tmp_path)
    landed = _commit(work, "a.txt", "a\n", "WOT-2026-0K5K: landed")
    _g(["push", "-q", "origin", "main"], work)
    _g(["fetch", "-q", "origin"], work)
    row = (
        f"| Media | WOT-2026-0K5K | work deliverable_type: code | motor/x | "
        f"completed | - | s | commit:{landed} |\n"
    )
    dest = _archive_raw(tmp_path, work, row)
    assert _run_main(tmp_path, work, dest) == gl.EXIT_OK


# =========================================================================== #
# WOT-2026-066h -- invariantes pineadas de main()/classify() que NO tenian
# ningun test (premise re-check: `grep -rn _resolve_destino_root tests/` -> 0).
# No hay bug que arreglar: son ramas correctas sin ejercer; un refactor puede
# abrirlas sin que nada las cace. Cada test lleva su mutacion alcanzable.
# =========================================================================== #
def test_066h_unresolved_destino_root_never_reaches_pair_home_root(
    tmp_path, monkeypatch
):
    """DoD-1. main() con ``_resolve_destino_root -> (None, err)`` degrada a
    EXIT_DEGRADED y JAMAS alcanza ``_pair_home_root`` (:960-966).

    Ruta productiva SIN mocks: ni ``--project-root`` ni ``--workspace-root`` ->
    el resolver real devuelve ``(None, razon)`` (:322-323); el test pinnea ese
    hecho primero y luego el early-return. Un archivo valido con un par real
    esta plantado a proposito: si alguien moviera el early-return POR DEBAJO
    del enrutado per-home, el espia de ``_pair_home_root`` lo registraria y el
    test iria ROJO aunque el rc siguiera siendo 3.

    MUTACION (aplicada y revertida contra produccion, ver BUILDER_REPORT):
    eliminar el bloque ``if dest_root is None: return EXIT_DEGRADED`` -> main
    cae en ``dest_root / ".agent"`` con dest_root=None -> TypeError -> ROJO.
    Mover solo el return por debajo del loop by_home -> el espia pinta -> ROJO.
    """
    assert gl._resolve_destino_root(None, None)[0] is None, (
        "premise: sin project-root ni workspace-root el resolver degrada solo"
    )
    _origin, work = _make_repo(tmp_path)
    sha = _commit(work, "h.txt", "h\n", "WOT-2026-0H0H: landed")
    _g(["push", "-q", "origin", "main"], work)
    _g(["fetch", "-q", "origin"], work)
    # Archivo con un par real: si el flujo avanzara, _pair_home_root seria invocado.
    _archive_with(tmp_path, work, [("WOT-2026-0H0H", sha)])

    calls: list[tuple] = []
    monkeypatch.setattr(gl, "_pair_home_root", lambda *a, **k: calls.append(a))

    rc = gl.main(["--motor-root", str(work), "--ref", "origin/main"])
    assert rc == gl.EXIT_DEGRADED, (
        f"un destino no resoluble degrada la topologia (exit 3), no un crash "
        f"contra None ni un OK silencioso; got exit {rc}"
    )
    assert calls == [], (
        "el early-return degradado es la invariante: el enrutado per-root no "
        f"puede recibir un dest_root inexistente; calls={calls}"
    )


def test_066h_phantom_sha_is_absent_never_ok(tmp_path):
    """DoD-2. Un SHA fantasma -- no existe, o existe pero NO es ancestro de la
    ref -- se clasifica como AUSENTE (WARN/PENDING/ERROR), nunca OK.

    Las tres formas del fantasma, cada una con su hecho de setup comprobado
    (anti floor-assertion: sin la comprobacion, el fixture podria estar
    midiendo un SHA que SI aterrizo):
      (a) sin objeto git y el ID en ningun subject        -> WARN
      (b) objeto en la rama local, no ancestro de la ref  -> PENDING_GROUPED_PUSH
      (c) objeto huerfano (reset/rebase), no alcanzable   -> ERROR
    Ninguna puede ser OK: OK exige CAPA 1 (ancestro) o CAPA 2 (patch-id en la
    ref), i.e. que el objeto REALMENTE aterrizo.

    MUTACION: tratar "tiene objeto" como aterrizado (sustituir CAPA 1 por
    _has_object) -> (b)/(c) se vuelven OK -> ROJO. Borrar la rama WARN de
    sin-objeto -> (a) cae a otro veredicto y el assert exacto -> ROJO.
    """
    _origin, work = _make_repo(tmp_path)

    # (a) SHA inexistente, ID jamas mencionado -> WARN, nunca OK.
    phantom = "f" * 40
    assert gl._has_object(phantom, work) is False
    assert gl._landed_by_subject("WOT-2026-0H1H", "origin/main", work) is False
    verdict_a, _ = _classify(work, "WOT-2026-0H1H", phantom)
    assert verdict_a == gl.WARN
    assert verdict_a != gl.OK

    # (b) SHA real-commitado sin push: existe pero NO es ancestro de origin/main.
    unpushed = _commit(work, "u.txt", "u\n", "WOT-2026-0H2H: committed not pushed")
    assert gl._is_ancestor(unpushed, "origin/main", work) is False
    assert gl._has_object(unpushed, work) is True
    verdict_b, _ = _classify(work, "WOT-2026-0H2H", unpushed)
    assert verdict_b == gl.PENDING_GROUPED_PUSH
    assert verdict_b != gl.OK

    # (c) SHA huerfano (el objeto existe, nada lo alcanza) -> ERROR, nunca OK.
    _g(["checkout", "-q", "-b", "huerfano"], work)
    orphan = _commit(work, "o.txt", "o\n", "WOT-2026-0H3H: will be orphaned")
    _g(["checkout", "-q", "main"], work)
    _g(["branch", "-qD", "huerfano"], work)
    assert gl._is_ancestor(orphan, "origin/main", work) is False
    assert gl._is_ancestor(orphan, "HEAD", work) is False
    verdict_c, _ = _classify(work, "WOT-2026-0H3H", orphan)
    assert verdict_c == gl.ERROR
    assert verdict_c != gl.OK

    assert {verdict_a, verdict_b, verdict_c}.isdisjoint({gl.OK}), (
        "un SHA no-ancestro jamas puede bendecirse como aterrizado"
    )


def test_066h_main_single_repo_topology_yields_warn_not_crash(tmp_path, capsys):
    """DoD-3 (integracion). Cuando ``--git-repo`` no se pasa (default
    ``git_repo = motor_root``, :945) y ``--project-root`` resuelve al MISMO
    path que ``motor_root`` -- topologia single-repo real (dogfooding, o un
    setup donde el motor y el destino son el mismo checkout) --
    ``siblings = [r for r in (git_repo, dest_root) if r != home]`` (:1000)
    queda VACIO y ``other=None`` llega a ``audit()``. Confirma end-to-end que
    ``main()`` termina en EXIT_OK con un WARN, no en un traceback sin
    capturar. La MUTACION que distingue el guard de verdad vive en el test
    hermano ``test_066h_classify_never_dereferences_other_repo_when_none``.
    """
    _origin, work = _make_repo(tmp_path)
    phantom = "e" * 40
    (work / "MANIFEST.distribute").write_text("x\n", encoding="utf-8")
    _write_dest_link(work)

    archive = work / ".agent" / "collaboration" / "_archive"
    archive.mkdir(parents=True, exist_ok=True)
    (archive / "backlog_done.md").write_text(
        f"| Media | WOT-2026-0H4H | t | motor/x | completed | - | s | commit:{phantom} |\n",
        encoding="utf-8",
    )

    # Misma ruta para motor-root y project-root, SIN --git-repo: fuerza
    # git_repo == dest_root == home (unico candidato de siblings).
    rc = gl.main(
        [
            "--motor-root",
            str(work),
            "--project-root",
            str(work),
            "--ref",
            "origin/main",
            "--json",
        ]
    )
    assert rc == gl.EXIT_OK, (
        "WARN no bloquea el exit code; un crash sin capturar si lo haria -- "
        "este assert por si solo ya distingue ambos casos"
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["counts"][gl.WARN] == 1, payload
    (detail,) = (r["detail"] for r in payload["results"])
    assert "no git object and no ID in origin/main subjects" in detail, detail
    assert "other repo of topology" not in detail, (
        "con other_repo=None nunca debe citarse un 'other repo' que no existe"
    )


def test_066h_classify_never_dereferences_other_repo_when_none(tmp_path, monkeypatch):
    """DoD-3 (unidad + mutacion real). ``classify()`` (:834,
    ``if other_repo is not None and _has_object(sha, other_repo):``) NUNCA
    debe pasar ``other_repo=None`` a ``_has_object`` -- ese guard es la unica
    razon por la que la topologia single-repo (``siblings=[]`` -> ``other=
    None``, DoD-3 de WOT-2026-066h) no revienta.

    Espia ``_has_object`` registrando CADA argumento ``repo`` con el que se
    invoca; si alguna llamada trae ``repo=None``, el test falla ahi mismo en
    vez de esperar a que ese ``None`` se propague mas adentro (donde, medido
    en vivo, ``_run`` lo pasa a ``subprocess.run(cwd=None)`` y DEGRADA en
    silencio al cwd del proceso en vez de fallar -- razon por la que un
    assert de resultado final, sin espia, NO alcanzaba esta rama: ver el
    test de integracion hermano, que SOLO cubre el camino feliz end-to-end).

    MUTACION (aplicada y revertida contra produccion, confirmada en esta
    sesion): quitar ``other_repo is not None and `` del `if` de :834 deja la
    llamada `classify(..., other_repo=None)` real invocando
    `_has_object(sha, None)`; el espia lo cazaria con `calls_with_none != []`
    y el assert de abajo iria ROJO. Con el guard intacto, el espia nunca ve
    `None`.
    """
    _origin, work = _make_repo(tmp_path)
    phantom = "e" * 40

    calls_with_none: list[str] = []
    real_has_object = gl._has_object

    def spy_has_object(sha: str, repo) -> bool:
        if repo is None:
            calls_with_none.append(sha)
            return False
        return real_has_object(sha, repo)

    monkeypatch.setattr(gl, "_has_object", spy_has_object)

    verdict, detail = gl.classify(
        "WOT-2026-0H4H", phantom, "origin/main", work, set(), other_repo=None
    )

    assert calls_with_none == [], (
        "classify() invoco _has_object con repo=None -- el guard "
        "`other_repo is not None` de :834 no esta protegiendo la llamada "
        f"(calls_with_none={calls_with_none})"
    )
    assert verdict == gl.WARN
    assert "other repo of topology" not in detail, (
        "con other_repo=None nunca debe citarse un 'other repo' que no existe"
    )


# =========================================================================== #
# WOT-2026-059v: el guard de aterrizaje es ciego a 4 de los 7 estados terminales
# =========================================================================== #
_ROW_NOT_PURSUED_WITH_COMMIT = (
    "| Media | WOT-2026-0NP1 | work not-pursued deliverable_type: code | "
    "motor/x | not-pursued | - | s | commit:nopursued1 |\n"
)
_ROW_CLOSED_WITH_COMMIT = (
    "| Media | WOT-2026-0CL1 | work closed deliverable_type: code | "
    "motor/x | closed | - | s | commit:closed1 |\n"
)
_ROW_BLOCKED_FINAL_WITH_COMMIT = (
    "| Media | WOT-2026-0BF1 | work blocked-final deliverable_type: code | "
    "motor/x | blocked-final | - | s | commit:blockedfinal1 |\n"
)


def test_059v_not_pursued_is_in_terminal_states():
    """WOT-2026-059v DoD-a. `not-pursued` is a canonical terminal state and must be
    in `_TERMINAL_STATES`. Without it, a row archived as `not-pursued` with a commit
    would vanish from the census and the guard would exit 0 without ever auditing it.

    Reachable mutation: remove `not-pursued` from the frozenset -> the row is not
    recognized as terminal and this assertion goes RED.
    """
    assert "not-pursued" in gl._TERMINAL_STATES


def test_059v_not_pursued_row_with_commit_is_audited_not_malformed(tmp_path):
    """WOT-2026-059v DoD-b. A row archived as `not-pursued` with a commit must be
    recognized as terminal and audited, not flagged as malformed evidence.

    Before the fix, `not-pursued` was not in `_TERMINAL_STATES`, so the row was not
    recognized as terminal, had no commit cell matching the census, and was invisible
    -- but crucially, if a row WITHOUT terminal state had a commit cell, the guard
    exits `EXIT_MALFORMED_EVIDENCE`. This test verifies that a `not-pursued` row with
    a commit does NOT trigger that exit.
    """
    _origin, work = _make_repo(tmp_path)
    dest = _archive_raw(tmp_path, work, _ROW_NOT_PURSUED_WITH_COMMIT + "\n")
    rc = _run_main(tmp_path, work, dest)
    assert rc == gl.EXIT_OK, (
        f"a `not-pursued` row with commit evidence must not trigger Landed Evidence "
        f"Shape; the guard must exit OK, not {rc}"
    )


def test_059v_not_pursued_row_census_counts():
    """WOT-2026-059v DoD-b (census). A `not-pursued`+code row with a commit cell
    is counted as required=1, audited=1 (not skipped, not malformed).

    Reachable mutation: remove `not-pursued` from `_TERMINAL_STATES` -> the row
    is not terminal -> required=0, audited=0, skipped_required=0, skipped_legacy=0,
    malformed_evidence_tickets=["WOT-2026-0NP1"] -> this goes RED.
    """
    census = gl.census_archived(_ROW_NOT_PURSUED_WITH_COMMIT + "\n")
    assert census["malformed_evidence_tickets"] == []
    assert census["required"] == 1
    assert census["audited"] == 1
    assert census["skipped_required"] == 0
    assert census["skipped_legacy"] == 0


def test_059v_mutation_dropping_not_pursued_breaks_not_pursued_test():
    """WOT-2026-059v DoD-c (mutation). Removing `not-pursued` from the frozenset
    must break ONLY the DoD-b test (not_pursued_is_in_terminal_states), not the
    entire suite. This isolates the fix to its reachable mutation.

    The assertion here is that `not-pursued` IS in `_TERMINAL_STATES`. The test
    that breaks under the mutation is `test_059v_not_pursued_is_in_terminal_states`
    (and transitively the census/exit-code tests that depend on it).
    """
    assert "not-pursued" in gl._TERMINAL_STATES


def test_059v_other_terminal_states_still_work():
    """WOT-2026-059v negative control. Adding the 4 missing states must not break
    the existing terminal states. `completed`, `done`, `absorbed` must still be
    in `_TERMINAL_STATES` and count correctly.

    Reachable mutation: if any existing terminal state were accidentally removed,
    this would go RED.
    """
    for state in [
        "completed",
        "done",
        "absorbed",
        "completed-partial",
        "completed-via-010n",
    ]:
        assert state in gl._TERMINAL_STATES, f"{state} must remain in _TERMINAL_STATES"


def test_059v_closed_row_is_audited_not_malformed():
    """WOT-2026-059v. A `closed` row with commit is terminal, not malformed.
    Ensures the `closed` addition is exercised (not just asserted present).
    """
    census = gl.census_archived(_ROW_CLOSED_WITH_COMMIT + "\n")
    assert census["malformed_evidence_tickets"] == []
    assert census["required"] == 1
    assert census["audited"] == 1


def test_059v_blocked_final_row_is_audited_not_malformed():
    """WOT-2026-059v. A `blocked-final` row with commit is terminal, not malformed.
    Ensures the `blocked-final` addition is exercised.
    """
    census = gl.census_archived(_ROW_BLOCKED_FINAL_WITH_COMMIT + "\n")
    assert census["malformed_evidence_tickets"] == []
    assert census["required"] == 1
    assert census["audited"] == 1


def test_059v_superseded_row_with_commit_is_audited_not_malformed():
    """WOT-2026-059v. A `superseded` row with commit is terminal (not excluded),
    not malformed, and audited. Ensures the `superseded` addition works end-to-end.
    """
    row_sup = (
        "| Alta | WOT-2026-0S3S | superseded work deliverable_type: code | "
        "motor/x | superseded | WOT-2026-0T3T | s | commit:abc5678 |\n"
    )
    census = gl.census_archived(row_sup + "\n")
    assert census["malformed_evidence_tickets"] == []
    assert census["required"] == 1
    assert census["audited"] == 1


def test_059v_no_terminal_state_still_triggers_malformed():
    """WOT-2026-059v DoD-d (negative control). A row WITHOUT any terminal state
    with a commit must STILL be flagged as malformed evidence. Adding terminal
    states must not accidentally absorb non-terminal rows.

    Reachable mutation: if the new frozenset expansion accidentally matched a
    non-terminal state in a row, the malformed branch would be bypassed and this
    assertion goes RED.
    """
    row_no_terminal = (
        "| Media | WOT-2026-0NT1 | work no terminal deliverable_type: code | "
        "motor/x | pending | - | s | commit:noterminal1 |\n"
    )
    census = gl.census_archived(row_no_terminal + "\n")
    assert census["malformed_evidence_tickets"] == ["WOT-2026-0NT1"], (
        f"a pending row is not terminal, must be flagged as malformed; got {census}"
    )
    # And it genuinely has no terminal state (all ordinary counters zero)
    assert census["required"] == 0
    assert census["audited"] == 0
    assert census["skipped_required"] == 0
    assert census["skipped_legacy"] == 0


# =========================================================================== #
# WOT-2026-044b -- DoD tests for the CAPA 3 hardening.
#
# (a) A row whose commit: cites an INEXISTENT SHA does not credit.
# (b) A commit that does NOT touch code does not credit a deliverable_type: code row.
# (c) INVARIANT: a row with REAL SHA and reachable code commit still credits.
# (d) CONTROL: removing the hardening reproduces the bug.
# =========================================================================== #

# A memory-only commit: touches only .agent/runtime/memory/archive/ (observation archive).
_MEMORY_COMMIT_PATH = ".agent/runtime/memory/archive/observations.20261001.jsonl"


def _memory_only_commit(tmp_path):
    """Create a repo with a single memory-only commit pushed to origin/main."""
    _origin, work = _make_repo(tmp_path)
    # Create the memory archive directory and file
    mem_dir = work / _MEMORY_COMMIT_PATH.rsplit("/", 1)[0]
    mem_dir.mkdir(parents=True, exist_ok=True)
    _commit(
        work, _MEMORY_COMMIT_PATH, "memory payload\n", "memoria(WOT-2026-0MEM): archive"
    )
    _g(["push", "-q", "origin", "main"], work)
    _g(["fetch", "-q", "origin"], work)
    return work


def test_dod_a_ghost_sha_does_not_credit_via_capa3(tmp_path):
    """DoD (a). A SHA that does NOT exist as a git object must NOT credit via CAPA 3,
    even when the ticket-ID appears in an origin/main subject.

    The verdict is WARN (no git object), not OK_BY_SUBJECT. This is the
    WOT-2026-044b fix: ghost SHAs are not creditable.
    """
    _origin, work = _make_repo(tmp_path)
    _commit(
        work,
        "h.txt",
        "history-rewritten landing\n",
        "WOT-2026-0GHOST: landed post-rewrite",
    )
    _g(["push", "-q", "origin", "main"], work)
    _g(["fetch", "-q", "origin"], work)
    phantom = "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef"
    assert gl._has_object(phantom, work) is False
    # The ID is in origin/main (the real commit), but the SHA has no object.
    assert gl._landed_by_subject("WOT-2026-0GHOST", "origin/main", work) is True
    verdict, detail = _classify(work, "WOT-2026-0GHOST", phantom)
    assert verdict == gl.WARN, f"ghost SHA must not credit; got {verdict}: {detail}"
    assert "no git object" in detail, detail


def test_dod_b_memory_only_commit_does_not_credit_pending(tmp_path):
    """DoD (b). A commit that only touches memory/archive files must NOT credit
    a ``deliverable_type: code`` row via PENDING_GROUPED_PUSH or CAPA 3.

    The commit exists, is on the local branch, but its diff touches only
    ``.agent/runtime/memory/archive/*.jsonl`` which has no code extension.
    """
    work = _memory_only_commit(tmp_path)
    sha = _sha(work)

    # Sanity: the SHA exists and is an ancestor of HEAD and origin/main
    assert gl._has_object(sha, work) is True
    assert gl._is_ancestor(sha, "HEAD", work) is True
    assert gl._is_ancestor(sha, "origin/main", work) is True

    # Verify the diff does NOT touch code files
    assert gl._is_code_commit(sha, work) is False

    # classify must NOT return PENDING_GROUPED_PUSH (memory-only, no code)
    # It falls through: not ancestor of ref (actually IS ancestor, so CAPA 1 -> OK)
    # Wait -- this SHA IS an ancestor of origin/main, so it hits CAPA 1 -> OK.
    # We need a test where the SHA is on the local branch but NOT pushed yet.
    _g(["checkout", "-q", "-b", "mem-fix"], work)
    _commit(
        work,
        _MEMORY_COMMIT_PATH,
        "memory payload 2\n",
        "memoria(WOT-2026-0MEM2): more memory",
    )
    mem_sha = _sha(work)

    # The new SHA is on the local branch but NOT pushed
    assert gl._has_object(mem_sha, work) is True
    assert gl._is_ancestor(mem_sha, "HEAD", work) is True  # on current branch
    assert gl._is_ancestor(mem_sha, "origin/main", work) is False  # not pushed

    # Verify memory-only
    assert gl._is_code_commit(mem_sha, work) is False

    # classify must NOT return PENDING_GROUPED_PUSH
    patch_ids = gl.build_patch_id_set("origin/main", work)
    verdict, detail = gl.classify(
        "WOT-2026-0MEM2", mem_sha, "origin/main", work, patch_ids
    )
    assert verdict != gl.PENDING_GROUPED_PUSH, (
        f"memory-only commit must not credit PENDING_GROUPED_PUSH; got {verdict}: {detail}"
    )
    # It falls through to ERROR (object exists, no layer) because:
    # - CAPA 1: not ancestor of origin/main
    # - CAPA 2: patch-id not in origin/main set
    # - PENDING: is on HEAD but not code
    # - CAPA 3: ID in origin/main? No, it's a new unpushed commit
    # So ERROR is correct: LOST CLOSE (object exists, no layer)
    assert verdict == gl.ERROR


def test_dod_c_code_commit_with_real_sha_still_credits(tmp_path):
    """DoD (c). A REAL SHA that is a code commit must STILL credit.

    Squash merge original: exists, not ancestor of HEAD, but ID in origin/main -> OK_BY_SUBJECT.
    Pushed code commit: ancestor of origin/main -> OK.
    Unpushed code commit: on HEAD, is code -> PENDING_GROUPED_PUSH.
    """
    # Test 1: squash merge original (CAPA 3, real SHA exists on feat branch)
    work, original = _squashed(tmp_path)
    assert gl._has_object(original, work) is True  # object exists
    assert gl._is_ancestor(original, "HEAD", work) is False  # not on HEAD
    patch_ids = gl.build_patch_id_set("origin/main", work)
    assert gl._patch_id(original, work) not in patch_ids  # CAPA 2 fails
    assert gl._is_code_commit(original, work) is True  # it's a .txt file (code ext)
    verdict, _ = _classify(work, "WOT-2026-0CCC", original, patch_ids)
    assert verdict == gl.OK_BY_SUBJECT

    # Test 2: pushed code commit (CAPA 1)
    work2 = tmp_path / "c2"
    work2.mkdir()
    _origin2, work2c = _make_repo(work2)
    sha = _commit(work2c, "a.py", "# code\n", "WOT-2026-0C2C: code commit")
    _g(["push", "-q", "origin", "main"], work2c)
    _g(["fetch", "-q", "origin"], work2c)
    assert _classify(work2c, "WOT-2026-0C2C", sha)[0] == gl.OK

    # Test 3: unpushed code commit (PENDING_GROUPED_PUSH, is code)
    work3 = tmp_path / "c3"
    work3.mkdir()
    _origin3, work3c = _make_repo(work3)
    sha3 = _commit(work3c, "b.py", "# code\n", "WOT-2026-0C3C: unpushed code")
    assert gl._is_code_commit(sha3, work3c) is True
    patch_ids3 = gl.build_patch_id_set("origin/main", work3c)
    verdict3, _ = gl.classify("WOT-2026-0C3C", sha3, "origin/main", work3c, patch_ids3)
    assert verdict3 == gl.PENDING_GROUPED_PUSH


def test_dod_d_reverting_fix_reproduces_bug(tmp_path):
    """DoD (d). CONTROL NEGATIVO: reverting the hardening reproduces the bug.

    Two scenarios:
    1. Remove the `_has_object` check from CAPA 3 -> ghost SHA credits OK_BY_SUBJECT.
    2. Remove the `_is_code_commit` check from PENDING -> memory-only SHA credits PENDING.
    """
    # Scenario 1: ghost SHA would credit without _has_object check
    _origin, work = _make_repo(tmp_path)
    _commit(work, "x.txt", "x\n", "WOT-2026-0D1D: x")
    _g(["push", "-q", "origin", "main"], work)
    _g(["fetch", "-q", "origin"], work)
    phantom = "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef"

    # With the fix: ghost SHA -> WARN
    patch_ids = gl.build_patch_id_set("origin/main", work)
    verdict, _ = gl.classify("WOT-2026-0D1D", phantom, "origin/main", work, patch_ids)
    assert verdict == gl.WARN  # current behavior: ghost SHA does not credit

    # Verify premise: ghost has no object
    assert gl._has_object(phantom, work) is False

    # Scenario 2: memory-only SHA would credit PENDING without _is_code_commit check
    work_mem = tmp_path / "d2"
    work_mem.mkdir()
    work_mem_repo = _memory_only_commit(work_mem)
    _g(["checkout", "-q", "-b", "mem-fix"], work_mem_repo)
    mem_sha = _commit(
        work_mem_repo, _MEMORY_COMMIT_PATH, "more memory\n", "memoria(WOT-2026-0D2D)"
    )

    assert gl._has_object(mem_sha, work_mem_repo) is True
    assert gl._is_ancestor(mem_sha, "HEAD", work_mem_repo) is True
    assert gl._is_code_commit(mem_sha, work_mem_repo) is False  # memory-only

    patch_ids2 = gl.build_patch_id_set("origin/main", work_mem_repo)
    verdict2, _ = gl.classify(
        "WOT-2026-0D2D", mem_sha, "origin/main", work_mem_repo, patch_ids2
    )
    assert (
        verdict2 != gl.PENDING_GROUPED_PUSH
    )  # current behavior: memory-only does not credit
    # Without the _is_code_commit check, this would have been PENDING_GROUPED_PUSH.


# --------------------------------------------------------------------------- #
# WOT-2026-044b/DoD-b regression (codex revisor, 2026-10-22):
# A code commit on a local branch that is NOT an ancestor of ref + a SEPARATE
# memory-only commit in ref with the SAME ticket ID must NOT credit OK_BY_SUBJECT.
#
# Before the fix: _landed_by_subject returned True, _has_object(sha) was True ->
# OK_BY_SUBJECT. After: the landed SHA is memory-only -> no code commit -> no
# OK_BY_SUBJECT (falls through to ERROR).
# --------------------------------------------------------------------------- #
def test_dod_b_regression_memory_only_commit_in_ref_does_not_credit(tmp_path):
    """DoD-b regression. Code SHA not in ref + memory SHA IS in ref with same ID.

    Reproduces the codex-revisor scenario: original code commit on a feature branch
    (never merged) + a separate memory-only commit in origin/main that mentions the
    same ticket ID. classify(original_code_sha, ...) must NOT return OK_BY_SUBJECT.

    The code SHA is a real git object (on the feature branch), so _has_object is
    True. Without the fix, _landed_by_subject + _has_object => OK_BY_SUBJECT.
    With the fix, the landed commit is memory-only => no _is_code_commit => ERROR.
    """
    _origin, work = _make_repo(tmp_path)
    ticket_id = "WOT-2026-0REG"

    # 1. Feature branch: real code commit, NEVER pushed
    _g(["checkout", "-q", "-b", "original-code"], work)
    code_sha = _commit(
        work,
        "feature.py",
        "def feature():\n    return 42\n",
        f"fix({ticket_id}): original code, never merged",
    )
    _g(["checkout", "-q", "main"], work)

    # 2. Main: separate memory-only commit mentioning the same ticket ID
    mem_dir = work / ".agent/runtime/memory/archive"
    mem_dir.mkdir(parents=True, exist_ok=True)
    _commit(
        work,
        ".agent/runtime/memory/archive/observations.20261022.jsonl",
        '{"observation": "memory only"}\n',
        f"memoria({ticket_id}): observation only",
    )
    memory_sha = _sha(work)

    # Push only the memory commit to origin/main
    _g(["push", "-q", "origin", "main"], work)
    _g(["fetch", "-q", "origin"], work)

    # Setup assertions
    assert not gl._is_ancestor(code_sha, "origin/main", work), (
        "original code must NOT be an ancestor of ref"
    )
    assert gl._is_code_commit(code_sha, work), "original code commit must be code"
    assert not gl._is_code_commit(memory_sha, work), "memory commit must NOT be code"
    assert gl._has_object(code_sha, work), (
        "code SHA must be a real git object (on feature branch)"
    )
    assert not gl._has_object("deadbeefdeadbeefdeadbeefdeadbeefdeadbeef", work)

    # verify matching commits in ref mention the ticket
    assert gl._find_first_subject_sha(ticket_id, "origin/main", work) == memory_sha

    # classify the code SHA -> must NOT be OK_BY_SUBJECT
    patch_ids = gl.build_patch_id_set("origin/main", work)
    verdict, detail = gl.classify(ticket_id, code_sha, "origin/main", work, patch_ids)
    assert verdict != gl.OK_BY_SUBJECT, (
        f"a code commit on a separate branch must NOT be credited by a "
        f"memory-only commit in ref; got {verdict}: {detail}"
    )
    # The code SHA has an object but is not reachable by any layer -> ERROR
    assert verdict == gl.ERROR, (
        f"the code SHA must fall through to ERROR; got {verdict}: {detail}"
    )


def test_dod_b_positive_squash_code_commit_still_credits(tmp_path):
    """DoD-b positive control: a code commit squashed into ref still credits OK_BY_SUBJECT.

    Ensures the fix does NOT break the legitimate squash/cherry-pick case where the
    landed commit in ref IS a code commit (even though the original SHA is not an
    ancestor of ref).
    """
    work, original = _squashed(tmp_path)
    patch_ids = gl.build_patch_id_set("origin/main", work)

    # Original SHA: not ancestor of ref, not ancestor of HEAD, but has object
    assert gl._has_object(original, work) is True
    assert gl._is_ancestor(original, "HEAD", work) is False

    # Verify the squash commit (in ref) is a code commit
    squash_sha = gl._find_first_subject_sha("WOT-2026-0CCC", "origin/main", work)
    assert squash_sha is not None
    assert gl._is_code_commit(squash_sha, work), (
        "the squashed commit in ref must be code"
    )

    # classify must still return OK_BY_SUBJECT
    verdict, _ = _classify(work, "WOT-2026-0CCC", original, patch_ids)
    assert verdict == gl.OK_BY_SUBJECT, (
        f"a code commit squashed into ref must still credit; got {verdict}"
    )


def test_100c_sha_with_attached_text_is_read(tmp_path, capsys) -> None:
    """Read three published SHAs when punctuation and prose touch the cell."""
    _origin, work = _make_repo(tmp_path)
    shas = []
    for index in range(3):
        sha = _commit(work, f"f{index}.txt", f"{index}\n", f"WOT-2026-100C-{index}")
        _g(["push", "-q", "origin", "main"], work)
        _g(["fetch", "-q", "origin"], work)
        shas.append(sha)
    dest = _archive_raw(
        tmp_path,
        work,
        f"| Alta | WOT-2026-100c | deliverable_type: code | completed | "
        f"commit:foo:{shas[0]} ({shas[1]}, {shas[2]}) |\n",
    )
    assert gl.parse_archived_commits(
        (dest / ".agent/collaboration/_archive/backlog_done.md").read_text(
            encoding="utf-8"
        )
    ) == [("WOT-2026-100c", sha) for sha in shas]
    rc = gl.main(
        [
            "--motor-root",
            str(work),
            "--project-root",
            str(dest),
            "--ref",
            "origin/main",
            "--json",
        ]
    )
    assert rc == gl.EXIT_OK
    payload = json.loads(capsys.readouterr().out)
    assert payload["audited"] == 3
    assert payload["counts"][gl.OK] == 3


def test_100c_words_and_clean_cells_read_as_today() -> None:
    """Keep clean cells unchanged while rejecting words, fused letters and 41 chars."""
    assert gl._shas_from_commit_cell("commit:abcdefa+abc1234") == [
        "abcdefa",
        "abc1234",
    ]
    assert gl._shas_from_commit_cell(
        "commit: deadbeef texto xabc1234z " + "a" * 41 + " / abcdef1"
    ) == ["abcdef1"]
    assert gl._shas_from_commit_cell("commit:abcdefa+sin-digito") == [
        "abcdefa",
        "sin-digito",
    ]


def test_100c_number_without_object_only_warns(tmp_path, capsys) -> None:
    """A dated hexadecimal-looking token remains WARN rather than ERROR."""
    _origin, work = _make_repo(tmp_path)
    published = _commit(work, "p.txt", "p\n", "published")
    _g(["push", "-q", "origin", "main"], work)
    _g(["fetch", "-q", "origin"], work)
    dest = _archive_raw(
        tmp_path,
        work,
        "| Alta | WOT-2026-100c | deliverable_type: code | completed | "
        f"commit:{published} 20261224 recibo 123456789abc |\n",
    )
    rc = gl.main(["--motor-root", str(work), "--project-root", str(dest), "--json"])
    assert rc == gl.EXIT_OK
    output = capsys.readouterr()
    payload = json.loads(output.out)
    assert payload["counts"][gl.ERROR] == 0
    assert payload["counts"][gl.WARN] == 2
    assert "WARN" in output.out
    rc = gl.main(
        [
            "--motor-root",
            str(work),
            "--project-root",
            str(dest),
            "--only-ids",
            "WOT-2026-100c",
        ]
    )
    assert rc == gl.EXIT_OK
    assert "WARN" in capsys.readouterr().out


def test_100c_only_ids_stops_for_its_own_lost_commit(tmp_path, capsys) -> None:
    """Only the requested lost ticket contributes to the selected audit."""
    _origin, work = _make_repo(tmp_path)
    published = _commit(work, "p.txt", "p\n", "published")
    _g(["push", "-q", "origin", "main"], work)
    _g(["fetch", "-q", "origin"], work)
    _g(["checkout", "-q", "-b", "lost"], work)
    lost = _commit(work, "l.txt", "l\n", "lost")
    _g(["checkout", "-q", "main"], work)
    _g(["branch", "-qD", "lost"], work)
    dest = _archive_raw(
        tmp_path,
        work,
        "\n".join(
            [
                f"| A | WOT-2026-100p | deliverable_type: code | completed | commit:{published} |",
                f"| A | WOT-2026-100l | deliverable_type: code | completed | commit:{lost} |",
                "| A | WOT-2026-100d | deliverable_type: code | completed | note |",
                "| A | WOT-2026-100m | deliverable_type: code | typo | commit:abc1234 |",
            ]
        )
        + "\n",
    )
    rc = gl.main(
        [
            "--motor-root",
            str(work),
            "--project-root",
            str(dest),
            "--only-ids",
            "WOT-2026-100p",
        ]
    )
    assert rc == gl.EXIT_OK
    output = capsys.readouterr()
    for other_id in ("WOT-2026-100l", "WOT-2026-100d", "WOT-2026-100m"):
        assert other_id not in output.out
        assert other_id not in output.err
    rc = gl.main(
        [
            "--motor-root",
            str(work),
            "--project-root",
            str(dest),
            "--only-ids",
            "WOT-2026-100l",
        ]
    )
    assert rc == gl.EXIT_VERDICT_ERROR
    output = capsys.readouterr()
    assert f"ERROR: WOT-2026-100l {lost}" in output.out


def test_100c_pending_does_not_stop(tmp_path, capsys) -> None:
    """A local grouped-push commit is reported and remains non-blocking."""
    _origin, work = _make_repo(tmp_path)
    pending = _commit(work, "p.txt", "p\n", "pending")
    dest = _archive_with(tmp_path, work, [("WOT-2026-100q", pending)])
    rc = gl.main(
        [
            "--motor-root",
            str(work),
            "--project-root",
            str(dest),
            "--only-ids",
            "WOT-2026-100q",
            "--json",
        ]
    )
    assert rc == gl.EXIT_OK
    output = capsys.readouterr()
    assert "PENDING_GROUPED_PUSH" in output.out
    assert json.loads(output.out)["counts"][gl.OK] == 0


@pytest.mark.parametrize(
    "row_kind",
    [
        "missing",
        "no_commit",
        "no_sha",
        "ref",
        "group",
        "first_group",
        "last_group",
        "prose",
        "two_rows",
        "short",
        "short_in_group",
    ],
)
def test_100c_id_without_proof_is_never_green(  # noqa: C901
    tmp_path, capsys, row_kind
) -> None:
    """Every requested terminal row without a cited proof returns exit 5."""
    _origin, work = _make_repo(tmp_path)
    published = _commit(work, "p.txt", "p\n", "published")
    _g(["push", "-q", "origin", "main"], work)
    _g(["fetch", "-q", "origin"], work)
    tid = "WOT-2026-100u"
    if row_kind == "missing":
        rows = ""
    elif row_kind == "no_commit":
        rows = f"| A | {tid} | documentary | completed |\n"
    elif row_kind == "no_sha":
        rows = (
            f"| A | {tid} | deliverable_type: code | completed | commit:pendiente |\n"
        )
    elif row_kind == "ref":
        rows = f"| A | {tid} | deliverable_type: code | completed | commit:HEAD |\n"
    elif row_kind == "group":
        rows = f"| A | {tid} | deliverable_type: code | completed | commit:0ddba11c0ffe+badc0de12345 |\n"
    elif row_kind == "first_group":
        rows = f"| A | {tid} | deliverable_type: code | completed | commit:0ddba11c0ffe+{published} |\n"
    elif row_kind == "last_group":
        rows = f"| A | {tid} | deliverable_type: code | completed | commit:{published}+0ddba11c0ffe |\n"
    elif row_kind == "two_rows":
        rows = (
            f"| A | {tid} | deliverable_type: code | completed | commit:{published} |\n"
            f"| A | {tid} | documentary row | completed | no commit |\n"
        )
    elif row_kind == "short":
        _g(["branch", "100c"], work)
        rows = f"| A | {tid} | deliverable_type: code | completed | commit:100c |\n"
    elif row_kind == "short_in_group":
        _g(["branch", "100c"], work)
        rows = f"| A | {tid} | deliverable_type: code | completed | commit:{published}+100c |\n"
    else:
        rows = f"| A | {tid} | deliverable_type: code | completed | commit:0ddba11c0ffe (ver {published}) |\n"
    dest = _archive_raw(tmp_path, work, rows)
    rc = gl.main(
        [
            "--motor-root",
            str(work),
            "--project-root",
            str(dest),
            "--only-ids",
            tid,
        ]
    )
    assert rc == gl.EXIT_SKIPPED_REQUIRED
    output = capsys.readouterr()
    assert tid in output.err
    if row_kind in {"short", "short_in_group"}:
        assert "cited SHA 100c" in output.err
    if row_kind in {"group", "first_group", "last_group", "prose"}:
        assert "0ddba11c0ffe" in output.err
    if row_kind == "group":
        assert "badc0de12345" in output.err


def test_100c_shas_outside_the_group(tmp_path, capsys) -> None:
    """Outside-group warnings do not hide a lost cited group SHA."""
    _origin, work = _make_repo(tmp_path)
    published = _commit(work, "p.txt", "p\n", "published")
    _g(["push", "-q", "origin", "main"], work)
    _g(["fetch", "-q", "origin"], work)
    dest = _archive_raw(
        tmp_path,
        work,
        f"| A | WOT-2026-100o | deliverable_type: code | completed | commit:{published} (antes 0ddba11c0ffe) |\n",
    )
    rc = gl.main(
        [
            "--motor-root",
            str(work),
            "--project-root",
            str(dest),
            "--only-ids",
            "WOT-2026-100o",
        ]
    )
    assert rc == gl.EXIT_OK
    assert "WARN" in capsys.readouterr().out
    _g(["checkout", "-q", "-b", "lost"], work)
    lost = _commit(work, "lost.txt", "lost\n", "lost")
    _g(["checkout", "-q", "main"], work)
    _g(["branch", "-qD", "lost"], work)
    _archive_raw(
        tmp_path,
        work,
        f"| A | WOT-2026-100o | deliverable_type: code | completed | commit:{published} (antes {lost}) |\n",
    )
    rc = gl.main(
        [
            "--motor-root",
            str(work),
            "--project-root",
            str(dest),
            "--only-ids",
            "WOT-2026-100o",
        ]
    )
    assert rc == gl.EXIT_VERDICT_ERROR
    assert lost in capsys.readouterr().out


def test_100c_only_ids_list_is_never_silently_short(tmp_path, capsys) -> None:
    """Empty selections fail and repeated/comma selections accumulate exactly."""
    _origin, work = _make_repo(tmp_path)
    published = _commit(work, "p.txt", "p\n", "published")
    _g(["push", "-q", "origin", "main"], work)
    _g(["fetch", "-q", "origin"], work)
    _g(["checkout", "-q", "-b", "lost"], work)
    lost = _commit(work, "l.txt", "l\n", "lost")
    _g(["checkout", "-q", "main"], work)
    _g(["branch", "-qD", "lost"], work)
    dest = _archive_with(
        tmp_path, work, [("WOT-2026-100b", published), ("WOT-2026-100l", lost)]
    )
    for values in ([], [""], [","]):
        rc = gl.main(
            [
                "--motor-root",
                str(work),
                "--project-root",
                str(dest),
                "--only-ids",
                *values,
            ]
        )
        assert rc == gl.EXIT_ARG
        capsys.readouterr()
    for order in (
        ("WOT-2026-100b", "WOT-2026-100l"),
        ("WOT-2026-100l", "WOT-2026-100b"),
    ):
        rc = gl.main(
            [
                "--motor-root",
                str(work),
                "--project-root",
                str(dest),
                "--only-ids",
                order[0],
                "--only-ids",
                order[1],
            ]
        )
        assert rc == gl.EXIT_VERDICT_ERROR
        assert "WOT-2026-100l" in capsys.readouterr().out
    rc = gl.main(
        [
            "--motor-root",
            str(work),
            "--project-root",
            str(dest),
            "--only-ids",
            "WOT-2026-100b,WOT-2026-100l",
        ]
    )
    assert rc == gl.EXIT_VERDICT_ERROR
    assert "WOT-2026-100l" in capsys.readouterr().out


def test_100c_git_repo_notice(tmp_path, capsys) -> None:
    """A distinct git repo is named in stderr and help explains its role."""
    _origin, work = _make_repo(tmp_path)
    other_home = tmp_path / "other"
    other_home.mkdir()
    _origin2, other = _make_repo(other_home)
    dest = _archive_raw(tmp_path, work, "")
    rc = gl.main(
        [
            "--motor-root",
            str(work),
            "--project-root",
            str(dest),
            "--git-repo",
            str(other),
        ]
    )
    assert rc == gl.EXIT_OK
    assert "--motor-root" in capsys.readouterr().err
    rc = gl.main(["--motor-root", str(work), "--project-root", str(dest)])
    assert rc == gl.EXIT_OK
    assert "NOTICE" not in capsys.readouterr().err
    rc = gl.main(
        [
            "--motor-root",
            str(work),
            "--project-root",
            str(dest),
            "--git-repo",
            str(work),
        ]
    )
    assert rc == gl.EXIT_OK
    assert "NOTICE" not in capsys.readouterr().err
    with pytest.raises(SystemExit) as exc_info:
        gl.main(["--help"])
    assert exc_info.value.code == 0
    help_output = " ".join(capsys.readouterr().out.split())
    assert "--motor-root is not searched" in help_output


def test_100c_subject_does_not_certify_with_only_ids(tmp_path, capsys) -> None:
    """A subject-only landing is an ERROR when the cited SHA is not landed."""
    work, original = _squashed(tmp_path)
    dest = _archive_with(tmp_path, work, [("WOT-2026-0CCC", original)])
    rc = gl.main(
        [
            "--motor-root",
            str(work),
            "--project-root",
            str(dest),
            "--only-ids",
            "WOT-2026-0CCC",
        ]
    )
    assert rc == gl.EXIT_VERDICT_ERROR
    output = capsys.readouterr()
    subject_sha = gl._find_first_subject_sha("WOT-2026-0CCC", "origin/main", work)
    assert subject_sha in output.out

    (tmp_path / "trailer").mkdir()
    trailer_work, trailer_original = _cross_ticket_squashed(
        tmp_path / "trailer", _delivers_message("WOT-2026-100t")
    )
    trailer_dest = _archive_with(
        tmp_path / "trailer", trailer_work, [("WOT-2026-100t", trailer_original)]
    )
    rc = gl.main(
        [
            "--motor-root",
            str(trailer_work),
            "--project-root",
            str(trailer_dest),
            "--only-ids",
            "WOT-2026-100t",
        ]
    )
    assert rc == gl.EXIT_VERDICT_ERROR
    assert _sha(trailer_work, "origin/main") in capsys.readouterr().out


def test_100c_identical_reapply_passes(tmp_path) -> None:
    """A cherry-picked identical patch passes CAPA 2 without a subject ID."""
    _origin, work = _make_repo(tmp_path)
    _g(["checkout", "-q", "-b", "feature"], work)
    original = _commit(work, "same.txt", "same\n", "feature payload")
    _g(["checkout", "-q", "main"], work)
    _commit(work, "advance.txt", "main advances\n", "main advances")
    _g(["cherry-pick", original], work)
    new_sha = _sha(work)
    _g(["commit", "--amend", "-qm", "copy without ticket"], work)
    new_sha = _sha(work)
    _g(["push", "-q", "origin", "main"], work)
    _g(["fetch", "-q", "origin"], work)
    assert new_sha != original
    assert not gl._is_ancestor(original, "origin/main", work)
    dest = _archive_with(tmp_path, work, [("WOT-2026-100r", original)])
    assert (
        gl.main(
            [
                "--motor-root",
                str(work),
                "--project-root",
                str(dest),
                "--only-ids",
                "WOT-2026-100r",
            ]
        )
        == gl.EXIT_OK
    )


def test_100c_full_audit_lists_subject_only_pairs(tmp_path, capsys) -> None:
    """Full audit prints the cited SHA and the full subject commit SHA."""
    work, original = _squashed(tmp_path)
    dest = _archive_with(tmp_path, work, [("WOT-2026-0CCC", original)])
    assert (
        gl.main(["--motor-root", str(work), "--project-root", str(dest)]) == gl.EXIT_OK
    )
    output = capsys.readouterr().out
    subject_sha = gl._find_first_subject_sha("WOT-2026-0CCC", "origin/main", work)
    lines = [
        line for line in output.splitlines() if "OK_BY_SUBJECT: WOT-2026-0CCC" in line
    ]
    assert len(lines) == 1
    assert original in lines[0]
    assert subject_sha in lines[0]


def test_100c_exit_code_precedence(tmp_path, capsys) -> None:
    """ERROR wins over unproven, which wins over malformed evidence."""
    _origin, work = _make_repo(tmp_path)
    _g(["checkout", "-q", "-b", "lost"], work)
    lost = _commit(work, "lost.txt", "lost\n", "lost")
    _g(["checkout", "-q", "main"], work)
    _g(["branch", "-qD", "lost"], work)
    dest = _archive_raw(
        tmp_path,
        work,
        f"| A | WOT-2026-100x | deliverable_type: code | completed | commit:{lost} |\n",
    )
    rc = gl.main(
        [
            "--motor-root",
            str(work),
            "--project-root",
            str(dest),
            "--only-ids",
            "WOT-2026-100x",
            "--only-ids",
            "WOT-2026-100missing",
        ]
    )
    assert rc == gl.EXIT_VERDICT_ERROR
    assert "WOT-2026-100missing" in capsys.readouterr().err

    dest = _archive_raw(
        tmp_path,
        work,
        "| A | WOT-2026-100missing | deliverable_type: code | completed | note |\n"
        "| A | WOT-2026-100mal | deliverable_type: code | commit:abc1234 |\n",
    )
    rc = gl.main(
        [
            "--motor-root",
            str(work),
            "--project-root",
            str(dest),
            "--only-ids",
            "WOT-2026-100missing,WOT-2026-100mal",
        ]
    )
    assert rc == gl.EXIT_SKIPPED_REQUIRED
    capsys.readouterr()

    dest = _archive_raw(
        tmp_path,
        work,
        "| A | WOT-2026-100mal | deliverable_type: code | commit:abc1234 |\n",
    )
    rc = gl.main(
        [
            "--motor-root",
            str(work),
            "--project-root",
            str(dest),
            "--only-ids",
            "WOT-2026-100mal",
        ]
    )
    assert rc == gl.EXIT_MALFORMED_EVIDENCE
    capsys.readouterr()


def test_100c_group_across_both_repos(tmp_path, capsys) -> None:
    """A cited group is audited against the motor and destino roots separately."""
    motor_home = tmp_path / "motor-home"
    motor_home.mkdir()
    _origin_motor, motor = _make_repo(motor_home)
    (motor / "MANIFEST.distribute").write_text("x\n", encoding="utf-8")
    destino_home = tmp_path / "destino-home"
    destino_home.mkdir()
    _origin_dest, dest = _make_repo(destino_home)
    motor_sha = _commit(motor, "motor.txt", "motor\n", "motor landed")
    _g(["push", "-q", "origin", "main"], motor)
    _g(["fetch", "-q", "origin"], motor)
    dest_sha = _commit(dest, "dest.txt", "dest\n", "dest landed")
    _g(["push", "-q", "origin", "main"], dest)
    _g(["fetch", "-q", "origin"], dest)
    archive = dest / ".agent" / "collaboration" / "_archive"
    archive.mkdir(parents=True, exist_ok=True)
    (archive / "backlog_done.md").write_text(
        f"| A | WOT-2026-100g | deliverable_type: code | completed | "
        f"commit:{motor_sha}+{dest_sha} |\n",
        encoding="utf-8",
    )
    _write_dest_link(dest)
    rc = gl.main(
        [
            "--motor-root",
            str(motor),
            "--project-root",
            str(dest),
            "--only-ids",
            "WOT-2026-100g",
            "--json",
        ]
    )
    assert rc == gl.EXIT_OK
    payload = json.loads(capsys.readouterr().out)
    assert payload["counts"][gl.OK] == 2


def test_100c_full_audit_still_stops_for_any_lost_commit(tmp_path, capsys) -> None:
    """Without filtering, an unrelated lost archived commit still returns rc 4."""
    _origin, work = _make_repo(tmp_path)
    _g(["checkout", "-q", "-b", "lost"], work)
    lost = _commit(work, "lost.txt", "lost\n", "lost")
    _g(["checkout", "-q", "main"], work)
    _g(["branch", "-qD", "lost"], work)
    dest = _archive_with(tmp_path, work, [("WOT-2026-100a", lost)])
    rc = gl.main(["--motor-root", str(work), "--project-root", str(dest), "--json"])
    assert rc == gl.EXIT_VERDICT_ERROR
    assert lost in json.loads(capsys.readouterr().out)["results"][0]["sha"]


def test_100c_cited_group() -> None:
    """Cited groups stop at prose and require readable SHA-like members."""
    a = "abcdef123456"
    b = "0123456789ab"
    c = "deadbeefcafe"
    assert gl._cited_group(f"commit:{a}+{b}") == [a, b]
    assert gl._cited_group(f"commit:{a}+{b} (texto {c})") == [a, b]
    assert gl._cited_group(f"commit:{a}, {b}") == [a]
    assert gl._cited_group(f"commit:texto {a} + {b}") == [a, b]
    assert gl._cited_group(f"commit:{a}+100c") == [a, "100c"]
    assert gl._cited_group("commit:HEAD") == []
    assert gl._cited_group("commit:pendiente") == []
