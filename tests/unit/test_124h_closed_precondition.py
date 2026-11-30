from __future__ import annotations

import subprocess
import sys
from pathlib import Path


SCRIPT = (
    Path(__file__).resolve().parents[2]
    / "scripts"
    / "preconditions"
    / "verify_124h_closed_precondition.py"
)


def _run(destination: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), str(destination)],
        capture_output=True,
        text=True,
        check=False,
    )


def test_fails_closed_when_124h_is_not_archived(tmp_path: Path) -> None:
    archive = tmp_path / ".agent" / "collaboration" / "_archive"
    archive.mkdir(parents=True)
    (archive / "backlog_done.md").write_text(
        "# Archive\n- WOT-2026-124g\n", encoding="utf-8"
    )

    result = _run(tmp_path)

    assert result.returncode == 1
    assert "WOT-2026-124h" in result.stderr
    assert "backlog_done.md" in result.stderr


def test_passes_when_124h_is_archived(tmp_path: Path) -> None:
    archive = tmp_path / ".agent" / "collaboration" / "_archive"
    archive.mkdir(parents=True)
    (archive / "backlog_done.md").write_text(
        "# Archive\n- WOT-2026-124h | not-pursued\n", encoding="utf-8"
    )

    result = _run(tmp_path)

    assert result.returncode == 0
    assert result.stderr == ""
