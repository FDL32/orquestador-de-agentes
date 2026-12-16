"""Build the deterministic test-suite manifest consumed by later preflight work."""

from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path


SCHEMA_VERSION = 1
HISTORY_WINDOW = 5
DEFAULT_HISTORY_RELATIVE = Path(".agent/runtime/pytest-safe/run_history.jsonl")
DEFAULT_MANIFEST_RELATIVE = Path(".agent/runtime/pytest-safe/tests_manifest.json")
GIT_TEST_PATTERNS = ("tests/**/test_*.py", "tests/test_*.py")
EXCLUDED_TEST_DIRECTORIES = frozenset({"sandbox", "debug", "deprecated"})
AREA_NAMES = frozenset({"unit", "root", "evals", "integration"})
HERMETICITY_VALUES = frozenset({"desconocido", "declarado", "medido"})
SPEED_THRESHOLDS = ((1.0, "rapida"), (10.0, "media"))


def _normalise_path(value: str) -> str:
    """Return a repository-relative path with deterministic separators.

    Before: a path may come from Git or a synthetic test fixture with either
        separator convention.
    During: replace separators and remove a harmless leading ``./``.
    After: return one stable POSIX-style relative spelling.
    """
    normalised = value.replace("\\", "/")
    while normalised.startswith("./"):
        normalised = normalised[2:]
    return normalised


def area_for_path(relative_path: str) -> str:
    """Return the exclusive area assigned by the manifest path rules.

    Before: ``relative_path`` is a repository-relative test filename.
    During: apply the three named subdirectory rules, then the direct-root
        ``tests/test_*.py`` rule; no area is inferred for an unknown layout.
    After: return one of ``unit``, ``evals``, ``integration`` or ``root``;
        raise ``ValueError`` when no rule applies.
    """
    path = _normalise_path(relative_path)
    for prefix, area in (
        ("tests/unit/", "unit"),
        ("tests/evals/", "evals"),
        ("tests/integration/", "integration"),
    ):
        if path.startswith(prefix) and path.endswith(".py"):
            return area
    if (
        path.startswith("tests/")
        and "/" not in path[len("tests/") :]
        and Path(path).name.startswith("test_")
        and path.endswith(".py")
    ):
        return "root"
    raise ValueError(f"test file has no area rule: {relative_path!r}")


def _is_live_test_file(path: str) -> bool:
    """Return whether a Git path belongs to the live pytest test census.

    Before: ``path`` is one candidate returned by ``git ls-files``.
    During: reject non-test Python files and the three pytest-excluded trees.
    After: return a boolean without touching the filesystem.
    """
    normalised = _normalise_path(path)
    parts = normalised.split("/")
    return (
        normalised.startswith("tests/")
        and normalised.endswith(".py")
        and Path(normalised).name.startswith("test_")
        and not EXCLUDED_TEST_DIRECTORIES.intersection(parts)
    )


def collect_test_files(project_root: Path) -> list[str]:
    """Collect the complete live test census from tracked Git paths.

    Before: ``project_root`` is a Git repository containing the delivery tree.
    During: run ``git ls-files`` with the two test globs, filter excluded trees,
        normalise paths, apply the area rules and sort once.
    After: return each live test file exactly once in lexical order; Git errors
        propagate because an incomplete census would make the manifest unsafe.
    """
    result = subprocess.run(  # noqa: S603 - fixed git census command
        ["git", "ls-files", "--", *GIT_TEST_PATTERNS],  # noqa: S607
        cwd=project_root,
        capture_output=True,
        text=True,
        check=True,
    )
    files = sorted(
        {
            _normalise_path(line.strip())
            for line in result.stdout.splitlines()
            if line.strip() and _is_live_test_file(line.strip())
        }
    )
    for path in files:
        area_for_path(path)
    return files


def _finished_runs(history_path: Path, history_window: int) -> list[dict]:
    """Read and select the newest finished full-suite history rows.

    Before: ``history_path`` may be absent or contain malformed telemetry rows.
    During: keep only finished ``level=all`` dictionaries and order them by
        ``finished_at``; malformed lines are ignored as telemetry is advisory.
    After: return at most ``history_window`` rows, newest first.
    """
    if history_window <= 0:
        raise ValueError("history_window must be positive")
    try:
        lines = history_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []

    candidates: list[tuple[int, dict]] = []
    for index, line in enumerate(lines):
        try:
            row = json.loads(line)
        except (json.JSONDecodeError, TypeError):
            continue
        if (
            isinstance(row, dict)
            and row.get("status") == "finished"
            and row.get("level") == "all"
        ):
            candidates.append((index, row))
    candidates.sort(
        key=lambda item: (str(item[1].get("finished_at") or ""), item[0]),
        reverse=True,
    )
    return [row for _, row in candidates[:history_window]]


def _duration_samples(runs: Sequence[dict]) -> dict[str, list[float]]:
    """Collect valid per-file duration samples from selected history rows.

    Before: ``runs`` contains the already-filtered full-suite history window.
    During: read only numeric ``top_files`` seconds and normalise each path.
    After: return deterministic keys mapped to their numeric samples.
    """
    samples: dict[str, list[float]] = {}
    for run in runs:
        top_files = run.get("top_files")
        if not isinstance(top_files, list):
            continue
        for item in top_files:
            if not isinstance(item, dict):
                continue
            file_name = item.get("file")
            seconds = item.get("seconds")
            if (
                not isinstance(file_name, str)
                or not file_name
                or not isinstance(seconds, (int, float))
                or isinstance(seconds, bool)
            ):
                continue
            samples.setdefault(_normalise_path(file_name), []).append(float(seconds))
    return samples


def _speed_bucket(duration_s: float | None) -> str:
    """Map a duration to a stable informational speed bucket.

    Before: ``duration_s`` is a median duration or ``None`` for no history.
    During: compare against the documented one- and ten-second thresholds.
    After: return ``sin_historia``, ``rapida``, ``media`` or ``lenta``.
    """
    if duration_s is None:
        return "sin_historia"
    for threshold, bucket in SPEED_THRESHOLDS:
        if duration_s < threshold:
            return bucket
    return "lenta"


def _source_metadata(runs: Sequence[dict], history_window: int) -> dict:
    """Return path-independent metadata describing the selected history rows.

    Before: ``runs`` is the selected newest full-suite history window.
    During: retain only stable provenance fields and the configured window.
    After: return JSON-compatible metadata with no machine-specific path.
    """
    return {
        "ventana": history_window,
        "corridas": [
            {
                "finished_at": run.get("finished_at"),
                "tested_commit_sha": run.get("tested_commit_sha"),
            }
            for run in runs
        ],
    }


def build_manifest(
    project_root: Path,
    *,
    history_path: Path | None = None,
    test_files: Sequence[str] | None = None,
    history_window: int = HISTORY_WINDOW,
    hermeticity: Mapping[str, str] | None = None,
) -> dict:
    """Build a deterministic manifest from the live census and run history.

    Before: ``project_root`` identifies the repository; optional inputs support
        isolated fixtures without changing the production defaults.
    During: select the newest full-suite rows, take the median duration per
        file, and leave hermeticity at ``desconocido`` unless a declarative
        mapping explicitly provides an allowed value.
    After: return a schema-valid manifest whose file entries are sorted and
        unique. The median is used so one anomalous run does not dominate.
    """
    if history_window <= 0:
        raise ValueError("history_window must be positive")
    history = history_path or project_root / DEFAULT_HISTORY_RELATIVE
    files = (
        collect_test_files(project_root)
        if test_files is None
        else sorted({_normalise_path(path) for path in test_files})
    )
    for path in files:
        area_for_path(path)

    runs = _finished_runs(history, history_window)
    samples = _duration_samples(runs)
    declared = hermeticity or {}
    entries = []
    for path in files:
        values = samples.get(path, [])
        duration = float(round(statistics.median(values), 2)) if values else None
        hermetic_value = declared.get(path, "desconocido")
        if hermetic_value not in HERMETICITY_VALUES:
            raise ValueError(f"invalid hermeticity for {path!r}: {hermetic_value!r}")
        entries.append(
            {
                "file": path,
                "area": area_for_path(path),
                "velocidad": _speed_bucket(duration),
                "duration_s": duration,
                "sin_historia": duration is None,
                "hermetico": hermetic_value,
            }
        )
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "fuentes": _source_metadata(runs, history_window),
        "ficheros": entries,
    }
    validate_manifest(manifest)
    return manifest


def validate_manifest(manifest: dict) -> None:
    """Reject manifests that cannot satisfy the classifier reader contract.

    Before: ``manifest`` is an arbitrary decoded JSON object.
    During: validate top-level keys, source metadata, entry types, allowed
        enums and duplicate-free file identity.
    After: return ``None`` for a valid manifest or raise ``ValueError`` with a
        fail-closed diagnostic for any missing or malformed contract element.
    """
    if not isinstance(manifest, dict):
        raise ValueError("manifest must be an object")
    if manifest.get("schema_version") != SCHEMA_VERSION:
        raise ValueError("unsupported or missing schema_version")
    sources = manifest.get("fuentes")
    entries = manifest.get("ficheros")
    if not isinstance(sources, dict) or not isinstance(entries, list):
        raise ValueError("manifest requires fuentes and ficheros")
    window = sources.get("ventana")
    runs = sources.get("corridas")
    if (
        not isinstance(window, int)
        or isinstance(window, bool)
        or window <= 0
        or not isinstance(runs, list)
    ):
        raise ValueError("fuentes has invalid ventana or corridas")

    required = {
        "file",
        "area",
        "velocidad",
        "duration_s",
        "sin_historia",
        "hermetico",
    }
    seen: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict) or not required.issubset(entry):
            raise ValueError("ficheros entry is missing a required key")
        file_name = entry["file"]
        duration = entry["duration_s"]
        if (
            not isinstance(file_name, str)
            or not file_name
            or file_name in seen
            or entry["area"] not in AREA_NAMES
            or entry["hermetico"] not in HERMETICITY_VALUES
            or not isinstance(entry["sin_historia"], bool)
            or (
                duration is not None
                and (
                    not isinstance(duration, (int, float)) or isinstance(duration, bool)
                )
            )
            or (entry["sin_historia"] and duration is not None)
        ):
            raise ValueError(f"invalid ficheros entry: {entry!r}")
        seen.add(file_name)


def write_manifest(manifest: dict, output_path: Path) -> None:
    """Validate and write a canonical UTF-8 manifest file.

    Before: ``manifest`` may have been assembled by a caller and ``output_path``
        may not yet exist.
    During: validate before creating parent directories and serialize with
        sorted keys plus a final newline.
    After: the target contains one deterministic JSON representation.
    """
    validate_manifest(manifest)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def main(argv: Sequence[str] | None = None) -> int:
    """Generate the production manifest from command-line paths.

    Before: command-line arguments identify an optional project root, history,
        output path and history window.
    During: resolve relative paths against the project root and build/write the
        validated manifest.
    After: return zero after a successful write; exceptions remain visible to
        the caller instead of producing a partial manifest.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", type=Path, default=Path.cwd())
    parser.add_argument("--history", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--history-window", type=int, default=HISTORY_WINDOW)
    args = parser.parse_args(argv)

    project_root = args.project_root.resolve()
    history = args.history or project_root / DEFAULT_HISTORY_RELATIVE
    output = args.output or project_root / DEFAULT_MANIFEST_RELATIVE
    if not history.is_absolute():
        history = project_root / history
    if not output.is_absolute():
        output = project_root / output
    write_manifest(
        build_manifest(
            project_root,
            history_path=history,
            history_window=args.history_window,
        ),
        output,
    )
    print(output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
