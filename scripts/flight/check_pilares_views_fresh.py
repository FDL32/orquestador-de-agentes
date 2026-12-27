"""Generate and verify role-scoped projections of the flight-pillar canon.

Before: the canonical pillar table is available in the motor repository.
During: project its current operational rows into deterministic Markdown views
and indices, recording the canonical SHA-256 in every generated view.
After: generation and verification are fail-closed; stale, edited, incomplete,
or unsafe references are rejected, and parent-check mode detects missing bridge
commits before a format change reaches the gate.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any


_VIEW_FILES = {"CO": "vista_CO.md", "IM": "vista_IM.md", "TR": "vista_TR.md"}
_INDEX_FILES = ("indice_messageid.md", "indice_fuente_larga.md", "alias_ids.md")
_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
)
_ACTIVITY_PREFIX = "<!-- ACTIVIDAD:"
_ACTIVITY_RE = re.compile(
    r"^<!-- ACTIVIDAD: ([^|]+) \| ([^|]+) \| ([^|]+) \| "
    r"dueno=([^|]+) \| programa=([^|]+) \| control=([^|]+) \| deuda=([^|]+) -->$"
)
_ACTIVITY_UNIVERSE_PATTERNS = (
    "AGENTS.md",
    "CLAUDE.md",
    "CONSTITUTION.md",
    "INTERACTION_MODES.md",
    ".claude/rules/**/*.md",
    ".agent/rules/common/**/*.md",
    "prompts/**/*.md",
    "skills/**/SKILL.md",
    "docs/protocol/**/*.md",
)


def _posix_relative(path: Path, root: Path) -> str:
    """Return a root-relative path with the canonical slash separator."""
    return path.resolve().relative_to(root.resolve()).as_posix()


def _git_tracked_files(root: Path) -> tuple[str, list[str]]:
    """Return tracked paths and the enumeration mode, failing closed on git errors."""
    try:
        probe = subprocess.run(  # noqa: S603
            ["git", "-C", str(root), "rev-parse", "--show-toplevel"],  # noqa: S607
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
    except OSError as exc:
        raise ValueError(f"git universe probe failed: {exc}") from exc
    if probe.returncode == 0:
        git_root = Path(probe.stdout.strip()).resolve()
        if git_root != root.resolve():
            return "filesystem", [
                _posix_relative(path, root)
                for path in root.rglob("*")
                if path.is_file() and ".git" not in path.parts
            ]
        try:
            listing = subprocess.run(  # noqa: S603
                ["git", "-C", str(root), "ls-files", "-z"],  # noqa: S607
                capture_output=True,
                check=False,
            )
        except OSError as exc:
            raise ValueError(f"git file enumeration failed: {exc}") from exc
        if listing.returncode != 0:
            raise ValueError("git ls-files failed")
        return "git ls-files", [
            item.decode("utf-8") for item in listing.stdout.split(b"\0") if item
        ]
    if probe.returncode != 128:
        raise ValueError("git universe probe failed")
    return "filesystem", [
        _posix_relative(path, root)
        for path in root.rglob("*")
        if path.is_file() and ".git" not in path.parts
    ]


def _in_activity_universe(relative: str) -> bool:
    """Return whether a relative path matches one of the declared patterns."""
    if relative.startswith("prompts/vuelo_pilares_views/"):
        return False
    if relative in _ACTIVITY_UNIVERSE_PATTERNS[:4]:
        return True
    if relative.startswith(".claude/rules/") and relative.endswith(".md"):
        return True
    if relative.startswith(".agent/rules/common/") and relative.endswith(".md"):
        return True
    if relative.startswith("prompts/") and relative.endswith(".md"):
        return True
    if relative.startswith("skills/") and relative.endswith("/SKILL.md"):
        return True
    return relative.startswith("docs/protocol/") and relative.endswith(".md")


def _activity_universe(root: Path) -> tuple[str, list[str], list[str]]:
    """Enumerate the declared universe and all scanned files for R6."""
    mode, all_files = _git_tracked_files(root)
    universe = sorted(path for path in all_files if _in_activity_universe(path))
    return mode, universe, sorted(all_files)


def _activity_error(
    rule: str,
    relative: str,
    line_number: int,
    detail: str,
    identifier: str | None = None,
) -> ValueError:
    """Create a stable rule error naming the violated route and line."""
    if identifier is not None and rule.startswith("R") and int(rule[1:]) >= 2:
        detail = f"{identifier}: {detail}"
    return ValueError(f"{rule} at {relative}:{line_number}: {detail}")


def _resolve_activity_owner(
    project_root: Path,
    relative: str,
    line_number: int,
    lines: list[str],
    owner_reference: str,
    universe_set: set[str],
    identifier: str,
) -> str:
    """Resolve a local or textual remote owner.

    Before: ``owner_reference`` is the validated owner field of an activity.
    During: resolve ``aqui`` locally or find exactly one remote line beginning
    with the declared text.
    After: return the calculated ``route:line`` owner or raise R3.
    """
    if owner_reference == "aqui":
        if line_number + 1 > len(lines) or not lines[line_number].strip():
            raise _activity_error(
                "R3",
                relative,
                line_number,
                "dueno=aqui requires a non-empty following line",
                identifier,
            )
        return f"{relative}:{line_number + 1}"
    if owner_reference == "ninguno":
        return "ninguno"
    if "#" not in owner_reference:
        raise _activity_error(
            "R3", relative, line_number, "remote owner must use route#text", identifier
        )
    if ":" in owner_reference.split("#", 1)[0]:
        raise _activity_error(
            "R3", relative, line_number, "remote owner must use route#text", identifier
        )
    owner_path, owner_text = owner_reference.split("#", 1)
    if not owner_text or "-->" in owner_text:
        raise _activity_error(
            "R3", relative, line_number, "invalid remote owner text", identifier
        )
    if owner_path not in universe_set:
        raise _activity_error(
            "R3", relative, line_number, "remote owner is outside universe", identifier
        )
    try:
        owner_lines = (
            (project_root / owner_path).read_text(encoding="utf-8").splitlines()
        )
    except (OSError, UnicodeDecodeError) as exc:
        raise _activity_error(
            "R3", relative, line_number, "remote owner cannot be read", identifier
        ) from exc
    matches = [
        index
        for index, text in enumerate(owner_lines, start=1)
        if text.lstrip().startswith(owner_text)
    ]
    if len(matches) != 1:
        raise _activity_error(
            "R3",
            relative,
            line_number,
            f"remote owner text starts {len(matches)} lines",
            identifier,
        )
    return f"{owner_path}:{matches[0]}"


def _validate_activity_program(
    project_root: Path,
    relative: str,
    line_number: int,
    program: str,
    scanned_set: set[str],
    identifier: str,
) -> None:
    """Validate program paths and optional subcommands against scanned files.

    Before: ``program`` is the trimmed program field and ``scanned_set`` is the
    complete repository file universe.
    During: check each comma-separated path and whole-word subcommand.
    After: return normally or raise an R7 activity error.
    """
    if program == "ninguno":
        return
    parts = [item.strip() for item in program.split(",")]
    if any(not item or item == "ninguno" for item in parts):
        raise _activity_error(
            "R7", relative, line_number, "invalid programa list", identifier
        )
    for item in parts:
        fields = item.split()
        if len(fields) > 2:
            raise _activity_error(
                "R7",
                relative,
                line_number,
                f"invalid programa item: {item}",
                identifier,
            )
        program_path = fields[0]
        if program_path not in scanned_set:
            raise _activity_error(
                "R7",
                relative,
                line_number,
                f"program file is not versioned: {program_path}",
                identifier,
            )
        try:
            content = (project_root / program_path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise _activity_error(
                "R7",
                relative,
                line_number,
                f"program file cannot be read: {program_path}",
                identifier,
            ) from exc
        if (
            len(fields) == 2
            and re.search(rf"(?<![\w-]){re.escape(fields[1])}(?![\w-])", content)
            is None
        ):
            raise _activity_error(
                "R7",
                relative,
                line_number,
                f"program subcommand is absent: {fields[1]}",
                identifier,
            )


def _validate_activity_control(
    project_root: Path,
    relative: str,
    line_number: int,
    control: str,
    scanned_set: set[str],
    identifier: str,
) -> None:
    """Validate a control route and its literal key.

    Before: ``control`` is the trimmed control field and ``scanned_set`` is the
    complete repository file universe.
    During: verify the route, key shape, readability, and literal occurrence.
    After: return normally or raise an R8 activity error.
    """
    if control == "ninguno":
        return
    if control.count("#") != 1:
        raise _activity_error(
            "R8", relative, line_number, "control must use route#key", identifier
        )
    control_path, key = control.split("#", 1)
    if not control_path or not key or control_path not in scanned_set:
        raise _activity_error(
            "R8", relative, line_number, "invalid control route or key", identifier
        )
    try:
        content = (project_root / control_path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise _activity_error(
            "R8", relative, line_number, "control file cannot be read", identifier
        ) from exc
    if key not in content:
        raise _activity_error(
            "R8", relative, line_number, f"control key is absent: {key}", identifier
        )


def activity_anchor_index(root: Path) -> dict[str, dict[str, str]]:  # noqa: C901
    """Index and validate activity anchors in the declared document universe.

    Before: ``root`` contains the versioned canon and its procedural documents.
    During: enumerate the root, validate R1-R8 and resolve local owners to the
    line immediately following each anchor.
    After: return one stable record per ``A-NN`` or raise ``ValueError`` naming
    the rule and ``route:line``. The companion ACTIVITY_MAP stores source-file
    hashes; this function intentionally returns only the public index contract.
    """
    project_root = Path(root).resolve()
    mode, universe, scanned = _activity_universe(project_root)
    universe_set = set(universe)
    scanned_set = set(scanned)
    records: dict[str, dict[str, str]] = {}
    for relative in scanned:
        path = project_root / relative
        try:
            raw = path.read_bytes()
        except OSError as exc:
            raise ValueError(f"cannot read {relative}: {exc}") from exc
        if b"\0" in raw:
            continue
        try:
            lines = raw.decode("utf-8").splitlines()
        except UnicodeDecodeError as exc:
            raise ValueError(f"non-UTF-8 text in {relative}") from exc
        in_universe = relative in universe_set
        for line_number, line in enumerate(lines, start=1):
            if not line.lstrip().startswith(_ACTIVITY_PREFIX):
                continue
            if not in_universe:
                raise _activity_error(
                    "R6", relative, line_number, "anchor outside universe"
                )
            match = _ACTIVITY_RE.fullmatch(line.strip())
            if match is None:
                raise _activity_error(
                    "GRAMATICA", relative, line_number, "malformed activity anchor"
                )
            identifier, name, state, owner_reference, program, control, debt = (
                match.groups()
            )
            identifier = identifier.strip()
            name = name.strip()
            state = state.strip()
            owner_reference = owner_reference.strip()
            program = program.strip()
            control = control.strip()
            debt = debt.strip()
            if not re.fullmatch(r"A-\d{2}", identifier):
                raise _activity_error(
                    "R1", relative, line_number, "invalid activity id"
                )
            if identifier in records:
                raise _activity_error(
                    "R1", relative, line_number, "duplicate activity id", identifier
                )
            if state not in {"TIPIFICADA", "PARCIAL", "NO_TIPIFICADA"}:
                raise _activity_error(
                    "R2", relative, line_number, "invalid activity state", identifier
                )
            if debt not in {"pendiente", "ninguna"} and not re.fullmatch(
                r"WOT-\d{4}-\d{3}[a-z]{1,2}", debt
            ):
                raise _activity_error(
                    "R4", relative, line_number, "invalid deuda", identifier
                )
            owner = owner_reference
            if state == "TIPIFICADA" and debt != "ninguna":
                raise _activity_error(
                    "R4",
                    relative,
                    line_number,
                    "TIPIFICADA requires deuda=ninguna",
                    identifier,
                )
            if state != "TIPIFICADA" and debt == "ninguna":
                raise _activity_error(
                    "R4",
                    relative,
                    line_number,
                    "non-TIPIFICADA requires deuda!=ninguna",
                    identifier,
                )
            if owner == "ninguno" and state != "NO_TIPIFICADA":
                raise _activity_error(
                    "R5",
                    relative,
                    line_number,
                    "dueno=ninguno requires NO_TIPIFICADA",
                    identifier,
                )
            if state == "NO_TIPIFICADA" and owner != "ninguno":
                raise _activity_error(
                    "R5",
                    relative,
                    line_number,
                    "NO_TIPIFICADA requires dueno=ninguno",
                    identifier,
                )
            _validate_activity_program(
                project_root, relative, line_number, program, scanned_set, identifier
            )
            _validate_activity_control(
                project_root, relative, line_number, control, scanned_set, identifier
            )
            resolved_owner = _resolve_activity_owner(
                project_root,
                relative,
                line_number,
                lines,
                owner_reference,
                universe_set,
                identifier,
            )
            records[identifier] = {
                "nombre": name.strip(),
                "estado": state,
                "dueno": resolved_owner,
                "cita": f"{relative}#ACTIVIDAD: {identifier}"
                if owner_reference == "aqui"
                else owner_reference,
                "deuda": debt,
                "programa": program,
                "control": control,
                "fuente": f"{relative}:{line_number}",
            }
    if mode not in {"git ls-files", "filesystem"}:
        raise ValueError("unknown activity universe mode")
    return records


_ACTIVITY_HEADER = (
    "<!-- ACTIVITY_MAP_GENERATOR: scripts/flight/check_pilares_views_fresh.py -->"
)


def _activity_records_and_sources(
    root: Path,
) -> tuple[str, list[str], dict[str, dict[str, str]], dict[str, str]]:
    """Collect activity records plus hashes for files that contain anchors."""
    mode, universe, _ = _activity_universe(root)
    records = activity_anchor_index(root)
    source_paths = sorted(
        {record["fuente"].rsplit(":", 1)[0] for record in records.values()}
    )
    hashes = {
        path: hashlib.sha256((root / path).read_bytes()).hexdigest()
        for path in source_paths
    }
    return mode, universe, records, hashes


def _render_activity_map(
    mode: str,
    universe: list[str],
    records: dict[str, dict[str, str]],
    source_hashes: dict[str, str],
) -> str:
    """Render the deterministic seven-cell activity projection."""
    lines = [
        _ACTIVITY_HEADER,
        f"<!-- ACTIVITY_UNIVERSE: mode={mode}; files={len(universe)} -->",
        "<!-- ACTIVITY_SOURCE_SHA256: one hash per file containing an anchor -->",
    ]
    lines.extend(
        f"<!-- SOURCE_SHA256: {path} {digest} -->"
        for path, digest in source_hashes.items()
    )
    lines.append(
        "<!-- la etiqueta la declara el ancla; la semantica no se comprueba -->"
    )
    typed = [record for record in records.values() if record["estado"] == "TIPIFICADA"]
    controlled = [record for record in typed if record["control"] != "ninguno"]
    lines.extend(
        [
            f"<!-- TIPIFICADAS: {len(typed)}; con control: {len(controlled)} -->",
            "",
            "| id | nombre | dueno resuelto | estado | programa | control | deuda |",
            "|---|---|---|---|---|---|---|",
        ]
    )
    lines.extend(
        f"| {identifier} | {record['nombre']} | {record['dueno']} | {record['estado']} | {record['programa']} | {record['control']} | {record['deuda']} |"
        for identifier, record in sorted(records.items())
    )
    return "\n".join(lines) + "\n"


def _render_stable_activity_map(records: dict[str, dict[str, str]]) -> str:
    """Before: receive records from activity_anchor_index, already validated.
    During: cite by route and text (key ``cita``), without line numbers, counts or hashes.
    After: return the new-format map, admitted by the checker but not written by the generator.
    """
    typed = [record for record in records.values() if record["estado"] == "TIPIFICADA"]
    controlled = [record for record in typed if record["control"] != "ninguno"]
    lines = [
        _ACTIVITY_HEADER,
        "<!-- la etiqueta la declara el ancla; la semantica no se comprueba -->",
        f"<!-- TIPIFICADAS: {len(typed)}; con control: {len(controlled)} -->",
        "",
        "| id | nombre | dueno | estado | programa | control | deuda |",
        "|---|---|---|---|---|---|---|",
    ]
    lines.extend(
        f"| {identifier} | {record['nombre']} | {record['cita']} | {record['estado']} | {record['programa']} | {record['control']} | {record['deuda']} |"
        for identifier, record in sorted(records.items())
    )
    return "\n".join(lines) + "\n"


def _defaults(
    canon_path: Path | None, output_dir: Path | None, project_root: Path | None
) -> tuple[Path, Path, Path]:
    """Resolve paths without relying on the caller's current directory."""
    root = (
        Path(project_root)
        if project_root is not None
        else (
            Path(canon_path).parent
            if canon_path is not None
            else Path(__file__).parents[2]
        )
    )
    canon = (
        Path(canon_path)
        if canon_path is not None
        else root / ".agent/rules/common/vuelo_pilares.md"
    )
    output = (
        Path(output_dir)
        if output_dir is not None
        else root / "prompts/vuelo_pilares_views"
    )
    return root, canon, output


def _cells(line: str) -> list[str]:
    """Return stripped cells from a Markdown table row.

    Pipes literales en celdas del canon son ilegales y dan rc 1 (fail-closed;
    no se soportan escapes ni pipes en campos de la tabla).
    """
    cells = [cell.strip() for cell in line.strip().split("|")]
    if cells and not cells[0]:
        cells.pop(0)
    if cells and not cells[-1]:
        cells.pop()
    return cells


def _load_rows(canon_path: Path) -> list[dict[str, str]]:
    """Load the canonical eight-column pillar rows."""
    text = canon_path.read_text(encoding="utf-8")
    if not text or not text.endswith("\n"):
        raise ValueError("canonical file must be non-empty and end with a newline")
    rows: list[dict[str, str]] = []
    for line in text.splitlines():
        if not line.startswith("| P") or line.startswith("| Pilar"):
            continue
        cells = _cells(line)
        if len(cells) != 8:
            raise ValueError("canonical pillar rows must have eight columns")
        pillar, phrase, state, message_id, source, mechanism, ask, ambito = cells
        if state == "RATIFICADA":
            if not _UUID_RE.fullmatch(message_id):
                raise ValueError(f"invalid messageId for {pillar}")
            tokens = {token.strip() for token in re.split(r"[,/]", ambito)}
            if not ambito or not tokens <= {"CO", "IM", "TR", "G"}:
                raise ValueError(f"invalid ambito for {pillar}")
        elif state == "SUPERADA" and ambito != "HISTORICO":
            raise ValueError(f"SUPERADA row {pillar} must be HISTORICO")
        rows.append(
            {
                "pillar": pillar,
                "phrase": phrase,
                "state": state,
                "message_id": message_id,
                "source": source,
                "mechanism": mechanism,
                "ask": ask,
                "ambito": ambito,
            }
        )
    if not rows:
        raise ValueError("canonical file has no pillar rows")
    return rows


def _table(headers: list[str], rows: list[list[str]]) -> str:
    """Render a deterministic Markdown table."""
    line = "| " + " | ".join(headers) + " |\n"
    line += "|" + "|".join("---" for _ in headers) + "|\n"
    return line + "".join("| " + " | ".join(row) + " |\n" for row in rows)


def _write(path: Path, content: str) -> None:
    """Write UTF-8 text with explicit LF endings."""
    path.write_text(content.replace("\r\n", "\n"), encoding="utf-8", newline="\n")


def _flight_runtime_folders(project_root: Path) -> list[Path]:
    """Return existing flight runtime directories across nearby workspaces."""
    folders: list[Path] = []
    parent = project_root.resolve().parent
    for search_root in (parent, parent.parent, Path.home() / "Proyectos_Python"):
        if not search_root.is_dir():
            continue
        try:
            for item in search_root.iterdir():
                flight_base = item / ".agent/runtime/flight"
                if flight_base.is_dir():
                    folders.extend(p for p in flight_base.iterdir() if p.is_dir())
        except OSError:
            continue
    return folders


def _find_source_file(
    primary: str,
    project_root: Path,
    runtime_folders: list[Path] | None = None,
) -> Path | None:
    """Locate a source file; None searches folders now, a list is used as-is."""
    norm = Path(primary)
    if norm.is_absolute() or ".." in norm.parts:
        raise ValueError(f"source path must be relative: {primary}")
    direct = project_root / primary
    if direct.is_file():
        return direct
    env_flight = os.environ.get("FLIGHT_DIR")
    if env_flight:
        fpath = Path(env_flight)
        for cand in (fpath / primary, fpath / "diseno" / primary):
            if cand.is_file():
                return cand
    folders = (
        _flight_runtime_folders(project_root)
        if runtime_folders is None
        else runtime_folders
    )
    for folder in folders:
        for cand in (folder / primary, folder / "diseno" / primary):
            if cand.is_file():
                return cand
    return None


def _source_index(rows: list[dict[str, str]], project_root: Path) -> dict[str, str]:
    """Validate file-form sources and return pillar-to-source mappings."""
    result: dict[str, str] = {}
    runtime_folders: list[Path] | None = None
    for row in rows:
        source = row["source"].strip()
        if source.lower().startswith("sin_fichero:"):
            result[row["pillar"]] = source
            continue
        # A semicolon separates a primary relative path from an explanation.
        primary = source.split(";", 1)[0].strip()
        # Start with no folders; search them only if tree and FLIGHT_DIR do not resolve.
        found = _find_source_file(primary, project_root, [])
        if found is None:
            if runtime_folders is None:
                runtime_folders = _flight_runtime_folders(project_root)
            found = _find_source_file(primary, project_root, runtime_folders)
        if found is None and ("/" in primary or "\\" in primary):
            raise FileNotFoundError(f"source file not found: {primary}")
        result[row["pillar"]] = primary
    return result


def _read_index(path: Path) -> dict[str, Any]:
    """Read a generated JSON-in-Markdown or two-column table index."""
    text = path.read_text(encoding="utf-8")
    try:
        value = json.loads(text)
        if isinstance(value, dict):
            return value
    except json.JSONDecodeError:
        pass
    rows = [_cells(line) for line in text.splitlines() if line.startswith("|")]
    data = [row for row in rows if len(row) >= 2 and not set(row[0]) <= {"-"}]
    if len(data) < 2:
        raise ValueError(f"invalid index: {path}")
    result: dict[str, Any] = {}
    for row in data[1:]:
        result[row[0]] = json.loads(row[1]) if row[1].startswith("[") else row[1]
    return result


def resolve_alias(alias: str, alias_map: dict[str, str]) -> str:
    """Resolve an alias chain and reject missing, ambiguous, or cyclic maps."""
    folded: dict[str, list[str]] = {}
    for key in alias_map:
        folded.setdefault(key.casefold(), []).append(key)
    current = alias
    seen: set[str] = set()
    while True:
        matches = folded.get(current.casefold(), [])
        if len(matches) != 1:
            raise KeyError(f"unknown or ambiguous alias: {current}")
        key = matches[0]
        if key in seen:
            raise ValueError("circular alias")
        seen.add(key)
        target = alias_map[key]
        target_matches = folded.get(target.casefold(), [])
        if not target_matches:
            if not target or target != target.upper():
                raise KeyError(f"unknown alias target: {target}")
            return target
        current = target


def _render_view(rows: list[dict[str, str]], role: str, digest: str) -> str:
    """Render the deterministic content for a role view."""
    headers = [
        "Pilar",
        "Frase",
        "ESTADO",
        "messageId",
        "fuente larga",
        "mecanismo",
        "a quien preguntar",
        "ambito",
    ]
    selected = [
        row
        for row in rows
        if row["state"] == "RATIFICADA"
        and (
            role in row["ambito"].replace(" ", "").split(",")
            or "G" in row["ambito"].replace(" ", "").split(",")
        )
    ]
    body = _table(
        headers,
        [
            [
                row[key]
                for key in (
                    "pillar",
                    "phrase",
                    "state",
                    "message_id",
                    "source",
                    "mechanism",
                    "ask",
                    "ambito",
                )
            ]
            for row in selected
        ],
    )
    return f"<!-- CANON_SHA256: {digest} -->\n\n{body}"


def generate_views_and_indices(
    canon_path: Path | None = None,
    output_dir: Path | None = None,
    project_root: Path | None = None,
) -> dict[str, object]:
    """Generate role views, supporting indices and the activity projection."""
    root, canon, output = _defaults(canon_path, output_dir, project_root)
    rows = _load_rows(canon)
    digest = hashlib.sha256(canon.read_bytes()).hexdigest()
    output.mkdir(parents=True, exist_ok=True)
    generated: dict[str, object] = {"canon_sha256": digest, "files": {}}
    for role, filename in _VIEW_FILES.items():
        content = _render_view(rows, role, digest)
        _write(output / filename, content)
        generated["files"][filename] = digest  # type: ignore[index]

    message_index: dict[str, list[str]] = {}
    for row in rows:
        if row["state"] == "RATIFICADA":
            message_index.setdefault(row["message_id"], []).append(row["pillar"])
    message_rows = [
        [key, json.dumps(value, ensure_ascii=False)]
        for key, value in sorted(message_index.items())
    ]
    _write(
        output / "indice_messageid.md", _table(["messageId", "pilares"], message_rows)
    )
    source_index = _source_index(rows, root)
    _write(
        output / "indice_fuente_larga.md",
        _table(
            ["Pilar", "fuente larga"],
            [[key, value] for key, value in sorted(source_index.items())],
        ),
    )
    aliases = {token: token for token in ("CO", "IM", "TR", "G")}
    _write(
        output / "alias_ids.md",
        _table(
            ["alias", "id canonico"], [[key, value] for key, value in aliases.items()]
        ),
    )
    generated["files"].update({name: digest for name in _INDEX_FILES})  # type: ignore[union-attr]
    activity_mode, activity_universe, activity_records, source_hashes = (
        _activity_records_and_sources(root)
    )
    activity_content = _render_activity_map(
        activity_mode, activity_universe, activity_records, source_hashes
    )
    activity_path = output / "ACTIVITY_MAP.md"
    _write(activity_path, activity_content)
    generated["files"]["ACTIVITY_MAP.md"] = hashlib.sha256(  # type: ignore[index]
        activity_content.encode("utf-8")
    ).hexdigest()
    return generated


def _named_freshness_checks(  # noqa: C901
    root: Path, canon: Path, output: Path
) -> list[tuple[str, Any]]:
    """Build the named freshness checks shared by boolean and diagnostic callers.

    Before: ``canon`` and ``output`` identify the canonical source and its
    generated projection directory.
    During: prepare deterministic expectations and return one callable per
    independently diagnosable projection class.
    After: each callable raises a useful exception when its named class is
    stale or invalid; successful callables return ``None``.
    """
    rows = _load_rows(canon)
    digest = hashlib.sha256(canon.read_bytes()).hexdigest()
    expected = {*_VIEW_FILES.values(), *_INDEX_FILES, "ACTIVITY_MAP.md"}

    def output_set() -> None:
        actual = {path.name for path in output.glob("*.md")}
        if actual != expected:
            raise ValueError(f"expected {sorted(expected)}, found {sorted(actual)}")

    def view_check(role: str, filename: str) -> None:
        path = output / filename
        if not path.is_file():
            raise FileNotFoundError(path)
        expected_content = _render_view(rows, role, digest)
        if path.read_text(encoding="utf-8") != expected_content:
            raise ValueError("content mismatch")

    expected_messages: dict[str, list[str]] = {}
    for row in rows:
        if row["state"] == "RATIFICADA":
            expected_messages.setdefault(row["message_id"], []).append(row["pillar"])

    def message_index() -> None:
        path = output / "indice_messageid.md"
        if not path.is_file():
            raise FileNotFoundError(path)
        if _read_index(path) != expected_messages:
            raise ValueError("mapping mismatch")

    def source_index() -> None:
        path = output / "indice_fuente_larga.md"
        if not path.is_file():
            raise FileNotFoundError(path)
        expected_sources = _source_index(rows, root)
        if _read_index(path) != expected_sources:
            raise ValueError("mapping mismatch")

    def alias_ids() -> None:
        path = output / "alias_ids.md"
        if not path.is_file():
            raise FileNotFoundError(path)
        _read_index(path)

    def activity_map() -> None:
        activity_mode, activity_universe, activity_records, source_hashes = (
            _activity_records_and_sources(root)
        )
        expected_activity = _render_activity_map(
            activity_mode, activity_universe, activity_records, source_hashes
        )
        path = output / "ACTIVITY_MAP.md"
        if not path.is_file():
            raise FileNotFoundError(path)
        if path.read_text(encoding="utf-8") not in (
            expected_activity,
            _render_stable_activity_map(activity_records),
        ):
            raise ValueError("content mismatch")

    return [
        ("output set", output_set),
        *[
            (
                f"view {filename}",
                lambda role=role, filename=filename: view_check(role, filename),
            )
            for role, filename in _VIEW_FILES.items()
        ],
        ("message index", message_index),
        ("source index", source_index),
        ("alias ids", alias_ids),
        ("activity map", activity_map),
    ]


def _freshness_diagnostics(
    canon_path: Path | None = None,
    output_dir: Path | None = None,
    project_root: Path | None = None,
) -> list[str]:
    """Return named diagnostics for every failed freshness check.

    Before: optional paths follow the same defaults as the public checker.
    During: execute all named checks and retain each class-specific failure.
    After: return an empty list only when every check succeeds.
    """
    root, canon, output = _defaults(canon_path, output_dir, project_root)
    try:
        checks = _named_freshness_checks(root, canon, output)
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
        return [f"output set: {exc}"]
    failures: list[str] = []
    for label, check in checks:
        failure = _run_named_check(label, check)
        if failure is not None:
            failures.append(failure)
    return failures


def _run_named_check(label: str, check: Any) -> str | None:
    """Run one freshness check and format its named failure, if any."""
    try:
        check()
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
        return f"{label}: {exc}"
    return None


def verify_views_fresh(
    canon_path: Path | None = None,
    output_dir: Path | None = None,
    project_root: Path | None = None,
) -> bool:
    """Return whether every generated view, index and activity map is fresh."""
    return not _freshness_diagnostics(canon_path, output_dir, project_root)


def rollback_views(output_dir: Path, originals_dir: Path, manifest_path: Path) -> None:
    """Restore manifest-listed files and verify each restored SHA-256."""
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    files = manifest.get("files")
    if not isinstance(files, dict):
        raise ValueError("manifest files mapping is required")
    for relative, expected_hash in files.items():
        relative_path = Path(relative)
        if relative_path.is_absolute() or ".." in relative_path.parts:
            raise ValueError("manifest path escapes output directory")
        source = originals_dir / relative_path
        target = output_dir / relative_path
        if not source.is_file():
            raise FileNotFoundError(source)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        actual = hashlib.sha256(target.read_bytes()).hexdigest()
        if actual != expected_hash:
            raise ValueError(f"restored hash mismatch: {relative}")


def run_pilares_views_fresh_check(
    project_root: Path | str | None = None,
    canon_path: Path | None = None,
    output_dir: Path | None = None,
) -> tuple[int, list[str]]:
    """Run the check and return ``(exit_code, diagnostic_messages)``."""
    diagnostics = _freshness_diagnostics(
        canon_path, output_dir, Path(project_root) if project_root else None
    )
    if not diagnostics:
        return 0, ["pilares views are fresh"]
    return 1, diagnostics


_PILARES_CHECKER_PATH = "scripts/flight/check_pilares_views_fresh.py"
_PARENT_BRIDGE_MESSAGE = (
    "falta el commit puente: las vistas valen con el comprobador de este commit, "
    "pero no con el del anterior, y la puerta juzga con el que ya esta integrado. "
    "Que hacer:\n"
    "  1. Un commit previo que solo cambie scripts/flight/check_pilares_views_fresh.py "
    "para que admita las dos formas; sin tocar anclas ni vistas.\n"
    "  2. Ese commit pasa la puerta solo y queda integrado.\n"
    "  3. Este commit, encima: convierte las anclas y las vistas y retira la forma vieja.\n"
    "Molde: 28d2a89b0 y e9ec815e1 (WOT-2026-231y)."
)
_PARENT_WARNING_MESSAGE = (
    "AVISO el commit anterior tambien cambio el comprobador, y con el de antes "
    "estas vistas no valen. Si el anterior es el puente, tiene que quedar integrado "
    "antes de que este pase la puerta. Si estas rehaciendo ese commit (--amend), "
    "falta el puente: un commit previo en que el comprobador admita las dos formas."
)


def _git_checker_blob(root: Path, revision: str) -> bytes | None:
    """Read the checker blob from a revision, or return None when absent.

    Before: ``root`` is a Git repository and ``revision`` names a candidate
    commit or its first parent.
    During: query Git with the inherited environment and distinguish a missing
    revision or path from a failed blob read.
    After: return the exact checker bytes, ``None`` for an absent object, or
    raise when Git cannot read an object that exists.
    """
    git_executable = shutil.which("git")
    if git_executable is None:
        raise OSError("git executable not found")
    revision_probe = subprocess.run(  # noqa: S603
        [
            git_executable,
            "-C",
            str(root),
            "rev-parse",
            "--verify",
            f"{revision}^{{commit}}",
        ],
        capture_output=True,
        check=False,
    )
    if revision_probe.returncode != 0:
        return None
    tree_probe = subprocess.run(  # noqa: S603
        [
            git_executable,
            "-C",
            str(root),
            "ls-tree",
            "-z",
            revision,
            "--",
            _PILARES_CHECKER_PATH,
        ],
        capture_output=True,
        check=False,
    )
    if tree_probe.returncode != 0:
        detail = tree_probe.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git ls-tree failed: {detail}")
    if not tree_probe.stdout.strip():
        return None
    blob_probe = subprocess.run(  # noqa: S603
        [
            git_executable,
            "-C",
            str(root),
            "show",
            f"{revision}:{_PILARES_CHECKER_PATH}",
        ],
        capture_output=True,
        check=False,
    )
    if blob_probe.returncode != 0:
        detail = blob_probe.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git show failed: {detail}")
    return blob_probe.stdout


def _run_historical_checker(root: Path, checker_bytes: bytes) -> list[str]:
    """Run an extracted checker in a temporary directory and return failures.

    Before: ``checker_bytes`` came from a committed checker blob and ``root``
    is the live project tree to inspect.
    During: load the checker under a distinct module name, register it in
    ``sys.modules`` while it runs, then validate and call its public checker
    function.
    After: return its diagnostics when it rejects the tree, or an empty list;
    return a diagnostic for a non-zero result without diagnostics, and propagate
    any load, shape, or execution error to the caller.
    """
    with tempfile.TemporaryDirectory(prefix="pilares-views-parent-") as temporary:
        checker_path = Path(temporary) / "historical_checker.py"
        checker_path.write_bytes(checker_bytes)
        spec = importlib.util.spec_from_file_location(
            "historical_pilares_views_checker", checker_path
        )
        if spec is None or spec.loader is None:
            raise ImportError("could not load historical checker")
        module = importlib.util.module_from_spec(spec)
        module_name = "historical_pilares_views_checker"
        sys.modules[module_name] = module
        try:
            spec.loader.exec_module(module)
            checker = getattr(module, "run_pilares_views_fresh_check", None)
            if not callable(checker):
                raise AttributeError(
                    "historical checker has no run_pilares_views_fresh_check"
                )
            result = checker(root)
            if (
                not isinstance(result, tuple)
                or len(result) != 2
                or not isinstance(result[0], int)
                or not isinstance(result[1], list)
                or not all(isinstance(item, str) for item in result[1])
            ):
                raise TypeError("historical checker did not return (int, list[str])")
            if result[0] != 0:
                return result[1] or [
                    f"historical checker returned rc {result[0]} without diagnostics"
                ]
            return []
        finally:
            sys.modules.pop(module_name, None)


def _historical_diagnostics(
    root: Path, checker_bytes: bytes
) -> tuple[list[str] | None, str | None]:
    """Run one historical checker and capture expected execution failures.

    Before: ``checker_bytes`` is a committed checker blob and ``root`` is the
    tree under review.
    During: catch ordinary exceptions and ``SystemExit`` from loading or
    executing the old checker, while allowing ``KeyboardInterrupt`` through.
    After: return diagnostics on success or ``repr(error)`` on failure.
    """
    try:
        return _run_historical_checker(root, checker_bytes), None
    except (Exception, SystemExit) as exc:
        return None, repr(exc)


def _read_checker_or_warning(
    root: Path, revision: str
) -> tuple[bytes | None, str | None]:
    """Read one checker blob and turn read failures into an AVISO cause.

    Before: ``revision`` identifies ``HEAD`` or its first parent in ``root``.
    During: read the committed blob and catch only the execution failures that
    parent-check mode is required to downgrade to a warning.
    After: return the blob and no error, an absent blob and no error, or an
    absent blob plus the exception representation.
    """
    try:
        return _git_checker_blob(root, revision), None
    except (Exception, SystemExit) as exc:
        return None, repr(exc)


def _historical_result_if_changed(
    root: Path, checker_bytes: bytes, baseline: bytes
) -> tuple[list[str] | None, str | None]:
    """Run a historical checker only when its normalized bytes differ.

    Before: ``checker_bytes`` is a committed checker and ``baseline`` is the
    checker whose result is already known for the live tree.
    During: normalize CRLF to LF for the optimization and execute the old
    checker only when the bytes are genuinely different.
    After: return diagnostics, an empty successful result, or an execution
    error representation.
    """
    if checker_bytes.replace(b"\r\n", b"\n") == baseline.replace(b"\r\n", b"\n"):
        return [], None
    return _historical_diagnostics(root, checker_bytes)


def check_parent_views(project_root: Path | str | None = None) -> tuple[int, list[str]]:
    """Check the live views with this checker and the committed parent checker.

    Before: the project root is supplied explicitly or resolved using the
    module's normal defaults.
    During: reject stale live views, compare the checker in ``HEAD`` and its
    first parent, and report bridge or historical-checker warnings as required.
    After: return the pre-commit exit code and diagnostic lines; no repository
    file or Git object is modified.
    """
    root, _, _ = _defaults(None, None, Path(project_root) if project_root else None)
    own_code, own_messages = run_pilares_views_fresh_check(root)
    if own_code != 0:
        return 1, ["vistas desfasadas: regeneralas con --generate", *own_messages]

    head_checker, error = _read_checker_or_warning(root, "HEAD")
    if error is not None:
        return 0, [f"AVISO el comprobador de HEAD no se puede ejecutar: {error}"]
    if head_checker is None:
        return 0, ["OK no hay comprobador en HEAD"]

    own_bytes = Path(__file__).read_bytes().replace(b"\r\n", b"\n")
    head_result, error = _historical_result_if_changed(root, head_checker, own_bytes)
    if error is not None:
        return 0, [f"AVISO el comprobador de HEAD no se puede ejecutar: {error}"]
    if head_result:
        return 1, [_PARENT_BRIDGE_MESSAGE, *head_result]

    parent_checker, error = _read_checker_or_warning(root, "HEAD^")
    if error is not None:
        return 0, [f"AVISO el comprobador de HEAD^ no se puede ejecutar: {error}"]
    if parent_checker is None:
        return 0, [
            "OK las vistas valen con el comprobador de este commit y con el anterior"
        ]

    parent_result, error = _historical_result_if_changed(
        root, parent_checker, head_checker
    )
    if error is not None:
        return 0, [f"AVISO el comprobador de HEAD^ no se puede ejecutar: {error}"]
    if parent_result:
        return 0, [_PARENT_WARNING_MESSAGE, *parent_result]
    return 0, [
        "OK las vistas valen con el comprobador de este commit y con el anterior"
    ]


def main() -> int:
    """Provide the ``--generate``, ``--check`` and ``--check-parent`` CLI modes."""
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--generate", action="store_true")
    mode.add_argument("--check", action="store_true")
    mode.add_argument(
        "--check-parent",
        action="store_true",
        help="check views with this checker and its parent; use only --project-root",
    )
    parser.add_argument("--project-root", type=Path)
    parser.add_argument("--canon-path", type=Path)
    parser.add_argument("--output-dir", type=Path)
    args = parser.parse_args()
    if args.generate:
        generate_views_and_indices(args.canon_path, args.output_dir, args.project_root)
        return 0
    if args.check_parent:
        code, messages = check_parent_views(args.project_root)
        for message in messages:
            print(message)
        return code
    code, messages = run_pilares_views_fresh_check(
        args.project_root, args.canon_path, args.output_dir
    )
    for message in messages:
        print(message)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
