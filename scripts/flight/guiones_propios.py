"""Detect scripts that mention programs declared by activity anchors.

Before: receive isolated operations and flight directories plus the motor root.
During: inspect eligible scripts, compare their hashes with per-role state, and
report newly observed program mentions without launching any process.
After: return deterministic lines and a contract rc, retaining the prior scan
time on partial measurement and never launching a process.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import hashlib
import importlib.util
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Any


_EXTENSIONS = {".sh", ".py", ".ps1", ".cmd", ".bat"}
_STATE_VERSION = 1


def _load_module(name: str, filename: str) -> Any:
    """Load a sibling module by path.

    Before: ``filename`` names a module beside this script.
    During: load it without depending on the caller import path.
    After: return the loaded module or raise a clear runtime error.
    """
    path = Path(__file__).with_name(filename)
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"modulo ilegible: {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def indice_actividades(motor_root: Path) -> dict[str, dict[str, str]]:
    """Load the activity index from the canonical sibling implementation.

    Before: ``motor_root`` is the repository whose activities are authoritative.
    During: import ``check_pilares_views_fresh.py`` by its repository path.
    After: return its validated activity records.
    """
    module = _load_module(
        "guiones_propios_activity_index", "check_pilares_views_fresh.py"
    )
    return module.activity_anchor_index(Path(motor_root))


def _roster_role_key() -> Any:
    """Load the compatibility resolver used by the flight roster.

    Before: the sibling roster resolver is available beside this script.
    During: load it lazily by path.
    After: return the resolver module.
    """
    return _load_module("guiones_propios_roster_role_key", "roster_role_key.py")


def _decode(raw: bytes) -> str:
    """Decode raw script bytes as UTF-8 or marked UTF-16 text.

    Before: ``raw`` contains one eligible script's bytes.
    During: decode its BOM-marked encoding or UTF-8 with replacement.
    After: return searchable text without raising decoding errors.
    """
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace")
    return raw.decode("utf-8", errors="replace")


def _eligible(path: Path) -> bool:
    """Return whether a path has one of the five script extensions."""
    return path.is_file() and path.suffix.lower() in _EXTENSIONS


def _collect_scripts(
    ops_dir: Path, flight_dir: Path, lines: list[str]
) -> list[tuple[str, Path]]:
    """Collect eligible operations and design scripts in stable order.

    Before: directories are the scoped roots and ``lines`` receives diagnostics.
    During: inspect only operations' first level and recursive ``co<cifras>``
    design folders, reporting listing failures instead of hiding them.
    After: return display paths and filesystem paths sorted by display path.
    """
    found: list[tuple[str, Path]] = []
    if not ops_dir.is_dir():
        lines.append(f"NO_MEDIDO guion-propio ops-dir: no existe {ops_dir}")
    else:
        try:
            found.extend(
                (f"ops/{entry.name}", entry)
                for entry in ops_dir.iterdir()
                if _eligible(entry)
            )
        except OSError as exc:
            lines.append(f"NO_MEDIDO guion-propio ops-dir: {exc}")

    design = flight_dir / "diseno"
    if not design.is_dir():
        lines.append(f"NO_MEDIDO guion-propio diseno: no existe {design}")
    else:
        try:
            roots = sorted(
                (
                    item
                    for item in design.iterdir()
                    if item.is_dir() and re.fullmatch(r"co\d+", item.name)
                ),
                key=lambda item: item.name,
            )
        except OSError as exc:
            lines.append(f"NO_MEDIDO guion-propio diseno: {exc}")
            roots = []
        for root in roots:
            walk_errors: list[OSError] = []

            try:
                walked = os.walk(root, onerror=walk_errors.append, followlinks=False)
                for directory, _subdirs, filenames in walked:
                    for filename in filenames:
                        path = Path(directory) / filename
                        if _eligible(path):
                            relative = path.relative_to(root).as_posix()
                            found.append((f"diseno/{root.name}/{relative}", path))
            except OSError as exc:
                walk_errors.append(exc)
            lines.extend(
                f"NO_MEDIDO guion-propio diseno: {error}" for error in walk_errors
            )
    return sorted(found, key=lambda item: item[0])


def _parse_since(flight_dir: Path) -> float | None:
    """Read the active coordinator's timezone-aware ``since`` timestamp.

    Before: ``flight_roster.json`` contains active roles.
    During: resolve the sole coordinator compatibility key and parse ISO time.
    After: return epoch seconds or ``None`` for absent, ambiguous, or invalid data.
    """
    roster = flight_dir / "flight_roster.json"
    data = json.loads(roster.read_text(encoding="utf-8"))
    active = data["active_roles"]
    entry = _roster_role_key().orchestrator_entry(active)
    if not isinstance(entry, dict) or not isinstance(entry.get("since"), str):
        return None
    value = entry["since"].replace("Z", "+00:00")
    parsed = dt.datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        return None
    return parsed.timestamp()


def _state_path(ops_dir: Path, role: str) -> Path:
    """Return the per-role state path under operations."""
    return ops_dir / f"guiones_propios_vistos_{role}.json"


def _load_state(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    """Load and validate state, returning a diagnostic for malformed state.

    Before: ``path`` may be absent or contain prior scan state.
    During: validate the exact version, timestamp, and string-to-string hashes.
    After: return ``(None, None)`` for absent state, or a valid state/diagnostic.
    """
    if not path.exists():
        return None, None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, f"estado ilegible ({exc}); borra {path} para empezar de nuevo"
    valid = (
        isinstance(value, dict)
        and value.get("version") == _STATE_VERSION
        and (
            value.get("ultima_mirada") is None
            or (
                isinstance(value.get("ultima_mirada"), (int, float))
                and not isinstance(value.get("ultima_mirada"), bool)
            )
        )
        and isinstance(value.get("huellas"), dict)
        and all(
            isinstance(key, str) and isinstance(item, str)
            for key, item in value["huellas"].items()
        )
    )
    if not valid:
        return None, f"estado ilegible; borra {path} para empezar de nuevo"
    return value, None


def _save_state(path: Path, value: dict[str, Any]) -> None:
    """Atomically replace a role state file in its own directory.

    Before: ``value`` is the completed scan state.
    During: serialize to a same-directory temporary file and replace the target.
    After: the state file contains the new complete snapshot.
    """
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(
                value, handle, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            )
            handle.write("\n")
        os.replace(temporary, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary)


def _program_names(
    records: dict[str, dict[str, str]],
) -> dict[str, list[tuple[str, str]]]:
    """Map program basenames to activity ids and names.

    Before: activity records expose the declared program field.
    During: split entries and discard only the ``ninguno`` sentinel.
    After: return a deterministic basename map with full activity metadata.
    """
    result: dict[str, list[tuple[str, str]]] = {}
    for identifier, record in records.items():
        declared = record.get("programa", "ninguno")
        if declared == "ninguno":
            continue
        for item in declared.split(","):
            program_path = item.strip().split()[0]
            name = Path(program_path).name
            result.setdefault(name, []).append((identifier, record["nombre"]))
    return result


def _mentions(text: str, name: str) -> bool:
    """Return whether ``text`` contains ``name`` as a complete filename."""
    escaped = re.escape(name)
    return re.search(rf"(?<![A-Za-z0-9_-]){escaped}(?![A-Za-z0-9_-])", text) is not None


def revisa(  # noqa: C901
    rol: str,
    ops_dir: Path,
    flight_dir: Path,
    motor_root: Path,
    ahora: float | None = None,
) -> tuple[list[str], int]:
    """Scan isolated scripts and persist the per-role observation state.

    Before: paths identify only the caller's temporary or operational scopes.
    During: capture time first, resolve roster/index/state, inspect eligible
    scripts, and classify new versus previously reported hashes.
    After: return all output lines and rc 0/1/2; no process is launched.
    """
    now = time.time() if ahora is None else ahora
    ops_dir = Path(ops_dir)
    flight_dir = Path(flight_dir)
    motor_root = Path(motor_root)
    lines: list[str] = []
    measured = True
    map_failed = False
    try:
        records = indice_actividades(motor_root)
        if not records or not any(
            record.get("programa") != "ninguno" for record in records.values()
        ):
            lines.append("NO_MEDIDO guion-propio mapa: no hay programas")
            measured = False
            map_failed = True
            records = {}
    except Exception as exc:
        lines.append(f"NO_MEDIDO guion-propio mapa: {exc}")
        measured = False
        map_failed = True
        records = {}
    try:
        since = _parse_since(flight_dir)
    except Exception as exc:
        lines.append(f"NO_MEDIDO guion-propio roster: {exc}")
        since = None
    if since is None:
        if not any(line.startswith("NO_MEDIDO guion-propio roster:") for line in lines):
            lines.append(
                "NO_MEDIDO guion-propio roster: since ausente, ilegible o sin zona"
            )
        measured = False
    if map_failed or since is None:
        return lines, 2

    state_path = _state_path(ops_dir, rol)
    state, state_error = _load_state(state_path)
    if state_error:
        lines.append(f"NO_MEDIDO guion-propio estado: {state_error}")
        measured = False
    prior_hashes = state["huellas"] if state else {}
    last_seen = state.get("ultima_mirada") if state else None
    cutoff = min(since, last_seen) if isinstance(last_seen, (int, float)) else since
    scripts = _collect_scripts(ops_dir, flight_dir, lines)
    existing = {display for display, _path in scripts}
    if any(line.startswith("NO_MEDIDO") for line in lines):
        measured = False
    names = _program_names(records)
    current: dict[str, str] = {}
    new_by_activity: dict[str, list[str]] = {}
    new_displays: set[str] = set()
    already = 0
    for display, path in scripts:
        try:
            stat = path.stat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            lines.append(f"NO_MEDIDO guion-propio guion {display}: {exc}")
            measured = False
            continue
        stamp = max(stat.st_mtime, stat.st_ctime)
        if stamp < cutoff:
            continue
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            continue
        except OSError as exc:
            lines.append(f"NO_MEDIDO guion-propio guion {display}: {exc}")
            measured = False
            continue
        digest = hashlib.sha256(raw).hexdigest()
        text = _decode(raw)
        current[display] = digest
        matched: set[str] = set()
        for program, activities in names.items():
            if _mentions(text, program):
                matched.update(identifier for identifier, _name in activities)
        if not matched:
            continue
        if prior_hashes.get(display) == digest:
            already += 1
        else:
            new_displays.add(display)
            for identifier in matched:
                new_by_activity.setdefault(identifier, []).append(display)

    for identifier in sorted(new_by_activity):
        record = records[identifier]
        scripts_for_activity = sorted(new_by_activity[identifier])
        lines.append(
            f"AVISO guion-propio {identifier} {record['nombre']}: "
            f"{', '.join(scripts_for_activity)} | manda {record['dueno']}"
        )
    new_count = len(new_displays)
    lines.append(f"guiones propios: {new_count} nuevos, {already} ya avisados")
    if state_error is None and ops_dir.is_dir():
        complete = measured
        kept = (
            {key: value for key, value in prior_hashes.items() if key in existing}
            if complete
            else dict(prior_hashes)
        )
        kept.update({display: current[display] for display in new_displays})
        try:
            _save_state(
                state_path,
                {
                    "version": 1,
                    "ultima_mirada": now if complete else last_seen,
                    "huellas": kept,
                },
            )
        except OSError as exc:
            lines.insert(
                -1, f"NO_MEDIDO guion-propio estado: no se pudo guardar: {exc}"
            )
            measured = False
    rc = 2 if not measured else 1 if new_count else 0
    return lines, rc


def _safe_print(line: str) -> None:
    """Print one line while tolerating a console encoding mismatch."""
    try:
        print(line)
    except (UnicodeError, OSError):
        encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
        sys.stdout.write(
            line.encode(encoding, errors="backslashreplace").decode(encoding) + "\n"
        )


def main(argv: list[str] | None = None) -> int:
    """Parse the CLI, run one scan, and print its lines safely.

    Before: argv contains required isolated directory and role arguments.
    During: call ``revisa`` without launching external commands.
    After: return the scan contract rc.
    """
    parser = argparse.ArgumentParser()
    parser.add_argument("--ops-dir", required=True, type=Path)
    parser.add_argument("--flight-dir", required=True, type=Path)
    parser.add_argument("--rol", required=True, choices=("coordinadora", "supervisora"))
    parser.add_argument("--motor-root", type=Path, default=Path(__file__).parents[2])
    args = parser.parse_args(argv)
    lines, rc = revisa(args.rol, args.ops_dir, args.flight_dir, args.motor_root)
    for line in lines:
        _safe_print(line)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
