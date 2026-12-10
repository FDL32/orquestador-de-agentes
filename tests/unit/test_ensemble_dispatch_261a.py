from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest


sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import ensemble_dispatch as ed


def _git_repo(path: Path) -> Path:
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(
        ["git", "-C", str(path), "config", "user.email", "test@example.com"], check=True
    )
    subprocess.run(["git", "-C", str(path), "config", "user.name", "Test"], check=True)
    return path


def _commit(path: Path) -> None:
    subprocess.run(["git", "-C", str(path), "add", "."], check=True)
    subprocess.run(["git", "-C", str(path), "commit", "-qm", "initial"], check=True)


def _config() -> dict:
    profile = {
        "backend": "fake",
        "channel": "api",
        "model": "m1",
        "backend_key": "BA01",
        "data_sensitivity": "public",
        "write": False,
    }
    return {
        "backends": {"fake": {}},
        "ensemble_profiles": {
            "p_prop": profile,
            "p_chal": {**profile, "model": "m2", "backend_key": "BA11"},
        },
        "ensemble_registry": {
            "backend_keys": {
                "BA01": {"status": "active", "nivel": "medio"},
                "BA11": {"status": "active", "nivel": "medio"},
            },
            "roles": {"U4": {"nivel": "medio"}},
            "uso_maximo_por_tipo": {"medio": 100},
        },
    }


def _round_kwargs(tmp_path: Path) -> dict:
    return {
        "config": _config(),
        "project_root": tmp_path,
        "ticket": "T-261A",
        "task_type": "exploracion",
        "rol": "challenger",
        "phase": "DESIGN_REVIEW",
        "loop_id": "L-261A",
        "backend_key": "BA01",
        "sensitivity": "public",
    }


def test_snapshot_uses_committed_head_tree_and_nul_names(tmp_path, monkeypatch):
    repo = _git_repo(tmp_path / "repo")
    (repo / "carbón.md").write_text("ok", encoding="utf-8")
    _commit(repo)
    snapshot = ed.create_lens_snapshot(repo)
    assert (snapshot / "carbón.md").read_text(encoding="utf-8") == "ok"

    real_run = ed.subprocess.run

    def fake_run(command, *args, **kwargs):
        result = real_run(command, *args, **kwargs)
        if command[:4] == ["git", "ls-tree", "-r", "--name-only"]:
            result.stdout += b"extra.md\0"
        return result

    monkeypatch.setattr(ed.subprocess, "run", fake_run)
    with pytest.raises(ed.DispatchBlockedError):
        ed.create_lens_snapshot(repo)


def test_snapshot_ignores_staged_uncommitted_files(tmp_path):
    repo = _git_repo(tmp_path / "repo")
    (repo / "committed.md").write_text("ok", encoding="utf-8")
    _commit(repo)
    (repo / "staged.md").write_text("not in head", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "staged.md"], check=True)
    snapshot = ed.create_lens_snapshot(repo)
    assert (snapshot / "committed.md").exists()
    assert not (snapshot / "staged.md").exists()


def test_snapshot_extra_gitignored_globs_copies_only_truly_ignored_files(tmp_path):
    """A verifier needs gitignored content artifacts without readmitting WIP.

    Before: ``output/`` is gitignored (content artifacts, not source); a
        staged-but-uncommitted file under a tracked path is NOT gitignored
        (it is the exact leak `test_snapshot_ignores_staged_uncommitted_files`
        guards against).
    During: request ``output/*.html`` as an extra glob alongside an untracked
        file under a tracked, non-ignored directory.
    After: only the gitignored file is copied; the untracked-but-unignored
        file stays absent, same invariant as the staged-file test above.
    """
    repo = _git_repo(tmp_path / "repo")
    (repo / "committed.md").write_text("ok", encoding="utf-8")
    (repo / ".gitignore").write_text("output/\n", encoding="utf-8")
    _commit(repo)
    output_dir = repo / "output"
    output_dir.mkdir()
    (output_dir / "draft.html").write_text("<p>draft</p>", encoding="utf-8")
    (repo / "untracked_not_ignored.md").write_text("wip", encoding="utf-8")
    snapshot = ed.create_lens_snapshot(
        repo, extra_gitignored_globs=["output/*.html", "untracked_not_ignored.md"]
    )
    assert (snapshot / "output" / "draft.html").read_text(encoding="utf-8") == (
        "<p>draft</p>"
    )
    assert not (snapshot / "untracked_not_ignored.md").exists()


def test_no_substitute_rethrows_and_default_falls_back(tmp_path, monkeypatch):
    config = _config()
    monkeypatch.setattr(
        ed, "MODEL_FAMILY_MAP", {("fake", "m1"): "glm", ("fake", "m2"): "glm"}
    )
    calls = []

    def send(profile, *_args, **_kwargs):
        calls.append(profile)
        if profile == "p_prop":
            raise ed.TransportError("down", status=503, body="{}")
        return "ok"

    monkeypatch.setattr(ed, "send_to_profile", send)
    monkeypatch.setattr(ed, "smoke_profile", lambda *_args, **_kwargs: {"alive": True})
    kwargs = {
        k: v
        for k, v in _round_kwargs(tmp_path).items()
        if k not in {"config", "project_root"}
    }
    with pytest.raises(ed.TransportError):
        ed.run_loop_round(
            "p_prop",
            "x",
            config=config,
            project_root=tmp_path,
            no_substitute=True,
            **kwargs,
        )
    assert len(list(ed.read_scorecard_unified(tmp_path))) == 1
    assert not (tmp_path / ed.FALLBACK_EVENTS_REL).exists()
    calls.clear()
    fallback_root = tmp_path / "fallback"
    fallback_root.mkdir()
    assert (
        ed.run_loop_round(
            "p_prop", "x", config=config, project_root=fallback_root, **kwargs
        )
        == "ok"
    )
    assert calls == ["p_prop", "p_chal"]
    assert len(list(ed.read_scorecard_unified(fallback_root))) == 2
    assert (
        len(
            (fallback_root / ed.FALLBACK_EVENTS_REL)
            .read_text(encoding="utf-8")
            .splitlines()
        )
        == 1
    )


def test_watchdog_forwards_optional_authorization_and_no_substitute():
    values = dict(
        profile="p",
        content_file="c",
        ticket="t",
        task_type="x",
        rol="challenger",
        phase="DESIGN_REVIEW",
        loop_id="l",
        backend_key="b",
        data_sensitivity="public",
        ronda=1,
        context_kind="diff",
        commit_sha=None,
        challenge_nonce=None,
        author_model=None,
        reviewer_model=None,
        session_id=None,
        project_root=".",
        peticion_usuario="m",
        peticion_store_path=Path("s"),
        peticion_anchor="a",
        no_substitute=True,
    )
    command = ed._watchdog_child_argv(argparse.Namespace(**values))
    assert "--no-substitute" in command
    assert all(
        flag in command
        for flag in ("--peticion-usuario", "--peticion-store-path", "--peticion-anchor")
    )
    values.update(
        peticion_usuario=None,
        peticion_store_path=None,
        peticion_anchor=None,
        no_substitute=False,
    )
    command = ed._watchdog_child_argv(argparse.Namespace(**values))
    assert "--no-substitute" not in command
    assert all(
        flag not in command
        for flag in ("--peticion-usuario", "--peticion-store-path", "--peticion-anchor")
    )
    absent = dict(values)
    absent.pop("peticion_usuario")
    absent.pop("peticion_store_path")
    absent.pop("peticion_anchor")
    absent.pop("no_substitute")
    command = ed._watchdog_child_argv(argparse.Namespace(**absent))
    assert all(
        flag not in command
        for flag in (
            "--peticion-usuario",
            "--peticion-store-path",
            "--peticion-anchor",
            "--no-substitute",
        )
    )


def _authorization_fixture(root: Path, monkeypatch):
    flight = root / "flight"
    flight.mkdir()
    message_id = "77777777-7777-4777-8777-777777777777"
    anchor_id = "88888888-8888-4888-8888-888888888888"
    now = datetime.now(timezone.utc).replace(microsecond=123000)
    expires = now + timedelta(hours=1)
    literal = (
        f"AUTORIZO el relevo sintetico ticket -> p cuando el saliente llegue a "
        f"330k de contexto, hasta {expires.isoformat()}"
    )
    record = {
        "successors": ["ticket", "p"],
        "trigger_context_tokens": 330_000,
        "expires_at": expires.isoformat(),
        "literal_text": literal,
        "message_id": message_id,
        "text_sha256": hashlib.sha256(literal.encode("utf-8")).hexdigest(),
        "max_duration_hours": 12,
        "created_at": now.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
    }
    (flight / "autorizacion_cadena.json").write_text(
        json.dumps(record), encoding="utf-8"
    )
    store = root / "state.sqlite"
    connection = sqlite3.connect(store)
    connection.executescript(
        """
        CREATE TABLE orchestration_v2_projection_messages (
          message_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, run_id TEXT,
          node_id TEXT, role TEXT NOT NULL, streaming INTEGER NOT NULL,
          created_at TEXT NOT NULL, updated_at TEXT NOT NULL, payload_json TEXT NOT NULL
        );
        CREATE TABLE orchestration_v2_projection_threads (
          thread_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, title TEXT NOT NULL,
          default_provider TEXT NOT NULL, runtime_mode TEXT NOT NULL,
          interaction_mode TEXT NOT NULL, active_provider_thread_id TEXT,
          created_at TEXT NOT NULL, updated_at TEXT NOT NULL, archived_at TEXT,
          deleted_at TEXT, payload_json TEXT NOT NULL, provider_instance_id TEXT
        );
        """
    )
    thread_id = "11111111-1111-4111-8111-111111111111"
    connection.execute(
        "INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            thread_id,
            "project",
            "title",
            "provider",
            "default",
            "default",
            None,
            now.isoformat(),
            now.isoformat(),
            None,
            None,
            "{}",
            None,
        ),
    )
    anchor_time = (
        (now - timedelta(minutes=1))
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )
    for msg_id, role, text in (
        (anchor_id, "assistant", "anchor"),
        (message_id, "user", literal),
    ):
        created_at = anchor_time if msg_id == anchor_id else record["created_at"]
        payload = json.dumps(
            {
                "id": msg_id,
                "threadId": thread_id,
                "role": role,
                "text": text,
                "createdBy": "user" if role == "user" else "agent",
                "creationSource": "web" if role == "user" else "provider",
                "streaming": False,
                "createdAt": created_at,
                "updatedAt": created_at,
            }
        )
        connection.execute(
            "INSERT INTO orchestration_v2_projection_messages VALUES (?,?,?,?,?,?,?,?,?)",
            (
                msg_id,
                thread_id,
                "run",
                "node",
                role,
                0,
                created_at,
                created_at,
                payload,
            ),
        )
    connection.commit()
    connection.close()
    monkeypatch.setenv("FLIGHT_DIR", str(flight))
    return store, message_id, anchor_id, flight


def _premium_config() -> dict:
    config = _config()
    config["ensemble_profiles"]["p_prop"]["nivel"] = "alto"
    config["ensemble_registry"]["backend_keys"]["BA01"] = {
        "status": "active",
        "nivel": "premium",
        "niveles": ["premium"],
    }
    return config


def test_watchdog_child_authorization_is_forwarded_and_consumed_once(
    tmp_path, monkeypatch, capsys
):
    config = _premium_config()
    payload = tmp_path / "payload.md"
    payload.write_text("x", encoding="utf-8")
    store, message_id, anchor_id, flight = _authorization_fixture(tmp_path, monkeypatch)
    parent = argparse.Namespace(
        profile="p_prop",
        content_file=payload,
        ticket="T-261A",
        task_type="exploracion",
        rol="challenger",
        phase="DESIGN_REVIEW",
        loop_id="L-261A",
        backend_key="BA01",
        data_sensitivity="public",
        ronda=1,
        context_kind="diff",
        commit_sha=None,
        challenge_nonce=None,
        author_model=None,
        reviewer_model=None,
        session_id=None,
        project_root=tmp_path,
        peticion_usuario=message_id,
        peticion_store_path=store,
        peticion_anchor=anchor_id,
        no_substitute=False,
        watchdog_s=10,
    )
    monkeypatch.setattr(ed, "load_motor_config", lambda: config)
    monkeypatch.setattr(ed, "send_to_profile", lambda *_args, **_kwargs: "ok")
    child_argv = ed._watchdog_child_argv(parent)
    assert ed.main(child_argv[2:]) == 0
    ledger = flight / "autorizacion_cadena.ledger.jsonl"
    assert len(ledger.read_text(encoding="utf-8").splitlines()) == 1

    mutant_root = tmp_path / "mutant"
    mutant_root.mkdir()
    mutant_store, mutant_message, _mutant_anchor, mutant_flight = (
        _authorization_fixture(mutant_root, monkeypatch)
    )
    parent.project_root = mutant_root
    parent.content_file = payload
    parent.peticion_usuario = mutant_message
    parent.peticion_store_path = mutant_store
    mutant_argv = ed._watchdog_child_argv(parent)
    anchor_index = mutant_argv.index("--peticion-anchor")
    del mutant_argv[anchor_index : anchor_index + 2]
    assert ed.main(mutant_argv[2:]) != 0
    assert "[BLOCKED]" in capsys.readouterr().err
    mutant_ledger = mutant_flight / "autorizacion_cadena.ledger.jsonl"
    assert (
        not mutant_ledger.exists()
        or not mutant_ledger.read_text(encoding="utf-8").strip()
    )


def test_no_substitute_help_documents_launcher_clause(capsys):
    with pytest.raises(SystemExit):
        ed.main(["loop-round", "--help"])
    out = capsys.readouterr().out
    assert "--no-substitute" in out
    assert "el lanzador pasa el flag cuando el usuario nombra lentes" in " ".join(
        out.split()
    )


def test_cli_no_substitute_returns_error_and_default_returns_zero(
    tmp_path, monkeypatch
):
    config = _config()
    payload = tmp_path / "payload.md"
    payload.write_text("x", encoding="utf-8")
    monkeypatch.setattr(ed, "load_motor_config", lambda: config)
    monkeypatch.setattr(
        ed, "MODEL_FAMILY_MAP", {("fake", "m1"): "glm", ("fake", "m2"): "glm"}
    )
    calls = []

    def send(profile, *_args, **_kwargs):
        calls.append(profile)
        if profile == "p_prop":
            raise ed.TransportError("down", status=503, body="{}")
        return "ok"

    monkeypatch.setattr(ed, "send_to_profile", send)
    monkeypatch.setattr(ed, "smoke_profile", lambda *_args, **_kwargs: {"alive": True})
    common = [
        "loop-round",
        "--profile",
        "p_prop",
        "--content-file",
        str(payload),
        "--ticket",
        "T",
        "--task-type",
        "exploracion",
        "--rol",
        "challenger",
        "--phase",
        "DESIGN_REVIEW",
        "--loop-id",
        "L",
        "--backend-key",
        "BA01",
        "--data-sensitivity",
        "public",
        "--project-root",
        str(tmp_path),
    ]
    assert ed.main([*common, "--no-substitute"]) != 0
    calls.clear()
    assert ed.main(common) == 0
