from __future__ import annotations

import argparse
import subprocess
import sys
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
