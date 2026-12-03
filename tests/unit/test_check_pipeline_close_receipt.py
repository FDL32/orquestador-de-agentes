from __future__ import annotations

import json
from pathlib import Path

from scripts.flight import check_pipeline_close_receipt as receipt


def _write_receipt(root: Path, sha: str = "a" * 40) -> Path:
    phases = {
        "K": {
            "verdict": "GREEN",
            "started_at": "2026-01-01T00:00:00+00:00",
            "finished_at": "2026-01-01T00:01:00+00:00",
            "sha256": "k",
        },
        "L1": {
            "verdict": "GREEN",
            "started_at": "2026-01-01T00:01:01+00:00",
            "finished_at": "2026-01-01T00:02:00+00:00",
            "sha256": "l",
        },
        "PS": {
            "verdict": "GREEN",
            "started_at": "2026-01-01T00:02:01+00:00",
            "finished_at": "2026-01-01T00:03:00+00:00",
            "sha256": "p",
            "sha": sha,
        },
        "S": {
            "verdict": "GREEN",
            "started_at": "2026-01-01T00:03:01+00:00",
            "finished_at": "2026-01-01T00:04:00+00:00",
            "sha256": "s",
            "tested_sha": sha,
        },
        "PP": {
            "verdict": "GREEN",
            "started_at": "2026-01-01T00:04:01+00:00",
            "finished_at": "2026-01-01T00:05:00+00:00",
            "sha256": "q",
            "tested_sha": sha,
        },
    }
    path = (
        root
        / ".agent"
        / "runtime"
        / "pipeline_close"
        / f"receipt_{root.name}_{sha}.json"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"sha40": sha, "remote_sha": "b" * 40, "phases": phases}),
        encoding="utf-8",
    )
    return path


def test_verify_rejects_missing_receipt_and_accepts_valid_receipt(
    tmp_path: Path,
) -> None:
    sha = "a" * 40
    assert not receipt.verify(tmp_path, sha, tmp_path).ok
    _write_receipt(tmp_path, sha)
    assert receipt.verify(tmp_path, sha, tmp_path).ok


def test_verify_ensayo_allows_missing_final_receipt(tmp_path: Path) -> None:
    result = receipt.verify(tmp_path, "a" * 40, tmp_path, ensayo=True)
    assert result.ok
    assert "ensayo" in result.reason.lower()


def test_verify_rejects_sha_mismatch(tmp_path: Path) -> None:
    sha = "a" * 40
    _write_receipt(tmp_path, sha)
    path = next(
        (tmp_path / ".agent" / "runtime" / "pipeline_close").glob("receipt_*.json")
    )
    data = json.loads(path.read_text(encoding="utf-8"))
    data["phases"]["S"]["tested_sha"] = "c" * 40
    path.write_text(json.dumps(data), encoding="utf-8")
    result = receipt.verify(tmp_path, sha, tmp_path)
    assert not result.ok
    assert "sha" in result.reason.lower()
