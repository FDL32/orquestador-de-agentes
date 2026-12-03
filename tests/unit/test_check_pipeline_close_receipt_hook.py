from __future__ import annotations

from pathlib import Path

from scripts import check_guard_wiring as wiring, check_push_authority as authority


def test_native_receipt_warning_is_fail_open(
    monkeypatch, tmp_path: Path, capsys
) -> None:
    monkeypatch.setattr(authority, "git_common_dir", lambda _root: tmp_path / ".git")
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(
        authority, "write_manifest", lambda *args: tmp_path / "manifest"
    )
    monkeypatch.setattr(authority, "evaluate", lambda *args, **kwargs: 0)
    rc = authority.native_gate(
        tmp_path,
        "origin",
        "url",
        f"refs/heads/main {'a' * 40} refs/heads/main {'0' * 40}\n",
        env={},
    )
    assert rc == 0
    assert "recibo" in capsys.readouterr().err.lower()


def test_native_receipt_enforcement_rejects(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("PIPELINE_CLOSE_RECEIPT_ENFORCE", "1")
    monkeypatch.setattr(authority, "git_common_dir", lambda _root: tmp_path / ".git")
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(
        authority, "write_manifest", lambda *args: tmp_path / "manifest"
    )
    monkeypatch.setattr(authority, "evaluate", lambda *args, **kwargs: 0)
    assert (
        authority.native_gate(
            tmp_path,
            "origin",
            "url",
            f"x {'a' * 40} refs/heads/main {'0' * 40}\n",
            env={"PIPELINE_CLOSE_RECEIPT_ENFORCE": "1"},
        )
        == 1
    )


def test_guard_wiring_requires_dotted_module_import_form() -> None:
    good = wiring._python_invocations(
        "import scripts.flight.check_pipeline_close_receipt as check_pipeline_close_receipt\n"
        "check_pipeline_close_receipt.verify(root, sha, root)\n"
    )
    bad = wiring._python_invocations(
        "from scripts.flight import check_pipeline_close_receipt\n"
        "check_pipeline_close_receipt.verify(root, sha, root)\n"
    )
    assert ("check_pipeline_close_receipt.py", 1) in good
    assert not any(name == "check_pipeline_close_receipt.py" for name, _ in bad)
