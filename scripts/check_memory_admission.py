"""Emit and verify memory-admission receipts and guard staged archives.

Before: a tool request or a staged portable-memory archive is available to the
    caller.
During: the script validates the shared receipt contract, reads only declared
    memory surfaces, and never mutates anything in check or archive mode.
After: it returns 0 for an accepted measurement, 4 for a rejected contract,
    and 1 when a required measurement could not be made.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


MOTOR_ROOT = Path(__file__).resolve().parent.parent
RECEIPTS_REL = ".agent/runtime/memory/receipts"
LEDGER_NAME = "emisiones.jsonl"
LIFETIME = timedelta(hours=1)
EMITTER = "check_memory_admission.py"
DECISIONS = ("nueva", "fusion", "descartada")
SURFACES = (
    "motor_archive",
    "destino_archive",
    "backlog",
    "backlog_done",
    "memory_index",
)
SURFACE_STATES = ("leida", "ausente", "manual")
REQUIRED_FIELDS = (
    "id",
    "emisor",
    "emision",
    "caducidad",
    "ticket",
    "session_id",
    "file_path",
    "tool_name",
    "tool_input_resumen",
    "contenido_sha256",
    "destino_antes",
    "inventario",
    "destinos",
    "decision",
    "vecinos",
    "human_approved",
    "pasos",
)
STEPS_BEFORE = (
    "destino_declarado",
    "strict_antes",
    "sidecar_027j",
    "confirmacion_humana",
)
STEPS_AFTER = (
    "strict_despues",
    "promocion_curada",
    "commit",
    "check_promotion",
)
STEP_STATES = ("hecho", "pendiente", "no_aplica")
MEMORY_REL = ".agent/runtime/memory"
ARCHIVE_REL = f"{MEMORY_REL}/archive"
INCOMING = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REBASE_HEAD")


sys.path.insert(0, str(MOTOR_ROOT))
from bus.paired_destination import resolve_paired_destination  # noqa: E402, I001
from bus.portable_memory_archive import generate_stable_id  # noqa: E402
from bus.state_dialect import parse_state_projection  # noqa: E402

sys.path.insert(0, str(MOTOR_ROOT / ".agent" / "hooks"))
from claude_guard_entry import (  # noqa: E402
    _authorized_roots,
    _payload_paths,
    _select_root_for_paths,
    resolve_repo_root,
)
from pretooluse_memory_admit_notice import (  # noqa: E402
    _candidate_paths,
    _is_private_memory,
    _normalize_path,
)
from scripts.find_similar_signals import load_archive, load_backlog  # noqa: E402


class AdmissionError(Exception):
    """A receipt request is invalid or cannot be measured.

    Before: a caller is processing one request or receipt.
    During: the exception carries a short operator-facing reason.
    After: callers convert it into a stable admission return code.
    """


class MeasurementError(Exception):
    """A required filesystem or helper measurement failed.

    Before: a declared surface or process must be read.
    During: the error preserves the failing operation without a traceback.
    After: the caller reports ``NO MEDIDO`` and returns 1.
    """


class ArchiveError(Exception):
    """Git or staged archive data could not be measured.

    Before: archive-staged is inspecting the index or live observations.
    During: the first unreadable or malformed required artifact is retained.
    After: archive-staged reports ``NO MEDIDO`` and returns 1.
    """


def _failure(message: str, code: int = 4) -> int:
    """Print one stable failure line and return its admission code.

    Before: ``message`` is a concise reason for rejection or failed measurement.
    During: the line is written to stderr with the shared prefix.
    After: ``code`` is returned unchanged.
    """
    print(f"[memory-admission] {message}", file=sys.stderr)
    return code


def _text(value: object, field: str) -> str:
    """Require a non-empty text field.

    Before: ``value`` is an untrusted JSON field.
    During: type and whitespace are checked without coercion.
    After: the original string is returned or AdmissionError is raised.
    """
    if not isinstance(value, str) or not value.strip():
        raise AdmissionError(f"campo {field} falta o no es texto")
    return value


def _canonical_json(value: object) -> bytes:
    """Serialize JSON deterministically as UTF-8 bytes.

    Before: ``value`` contains only JSON-compatible request data.
    During: keys are ordered and whitespace is removed without ASCII escaping.
    After: identical values have identical bytes.
    """
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def _content_basis(tool_name: object, tool_input: object) -> dict[str, Any]:
    """Extract the text-changing fields for a supported write tool.

    Before: ``tool_name`` and ``tool_input`` come from a decoded tool envelope.
    During: Write, Edit, and MultiEdit fields are type-checked and defaults are
        made explicit.
    After: a canonical digest basis is returned, or the request is rejected.
    """
    name = _text(tool_name, "tool_name")
    if not isinstance(tool_input, dict):
        raise AdmissionError("campo tool_input falta o no es objeto")
    if name == "Write":
        content = _content_text(tool_input.get("content"), "content")
        return {"tool_name": name, "content": content}
    if name == "Edit":
        return {"tool_name": name, **_edit_fields(tool_input, "")}
    if name == "MultiEdit":
        edits = tool_input.get("edits")
        if not isinstance(edits, list) or not edits:
            raise AdmissionError("campo edits falta o no es una lista no vacia")
        selected: list[dict[str, Any]] = []
        for index, edit in enumerate(edits):
            if not isinstance(edit, dict):
                raise AdmissionError(f"edits[{index}] no es un objeto")
            selected.append(_edit_fields(edit, f"edits[{index}]."))
        return {"tool_name": name, "edits": selected}
    raise AdmissionError(f"tool_name no soportado: {name}")


def _content_text(value: object, field: str) -> str:
    """Require a string content field while allowing the empty string.

    Before: value is an untrusted text-changing tool field.
    During: only its type is checked; empty content remains meaningful.
    After: the original string is returned or AdmissionError is raised.
    """
    if not isinstance(value, str):
        raise AdmissionError(f"campo {field} falta o no es texto")
    return value


def _edit_fields(edit: dict[str, Any], prefix: str) -> dict[str, Any]:
    """Extract one Edit shape for Edit and MultiEdit uniformly.

    Before: edit is an object containing old/new text and optional replace_all.
    During: the two content fields and boolean default are validated once.
    After: the canonical edit fields are returned.
    """
    old = _content_text(edit.get("old_string"), f"{prefix}old_string")
    new = _content_text(edit.get("new_string"), f"{prefix}new_string")
    replace_all = edit.get("replace_all", False)
    if not isinstance(replace_all, bool):
        raise AdmissionError(f"{prefix}replace_all no es booleano")
    return {"old_string": old, "new_string": new, "replace_all": replace_all}


def _content_sha256(tool_name: object, tool_input: object) -> str:
    """Hash the canonical text-changing part of a tool request.

    Before: the supported tool envelope is available.
    During: the shared content basis is serialized and SHA-256 hashed.
    After: the same tool request always yields the same hexadecimal digest.
    """
    return hashlib.sha256(
        _canonical_json(_content_basis(tool_name, tool_input))
    ).hexdigest()


def _tool_summary(tool_input: object) -> str:
    """Create a deterministic length-only summary of tool input.

    Before: ``tool_input`` is a decoded JSON object.
    During: every textual field is represented by its name and character count.
    After: no original text is present in the returned summary.
    """
    if not isinstance(tool_input, dict):
        raise AdmissionError("tool_input falta o no es objeto")
    fields: list[str] = []

    def collect(value: object, prefix: str) -> None:
        if isinstance(value, str):
            fields.append(f"{prefix}:{len(value)}")
        elif isinstance(value, dict):
            for key in sorted(value):
                collect(value[key], f"{prefix}.{key}")
        elif isinstance(value, list):
            for index, item in enumerate(value):
                collect(item, f"{prefix}[{index}]")

    collect(tool_input, "tool_input")
    return "; ".join(fields)


def _candidate_text(tool_name: object, tool_input: object) -> str:
    """Extract only new text for the similarity candidate.

    Before: a supported tool envelope is available.
    During: Write content or Edit new_string values are joined in edit order.
    After: the candidate contains no route or old text.
    """
    basis = _content_basis(tool_name, tool_input)
    if basis["tool_name"] == "Write":
        return basis["content"]
    if basis["tool_name"] == "Edit":
        return basis["new_string"]
    return "\n".join(edit["new_string"] for edit in basis["edits"])


def _destination_before(path: Path) -> str:
    """Measure the destination bytes before a write.

    Before: ``path`` is an absolute candidate destination.
    During: existing bytes are hashed; a missing file is represented explicitly.
    After: a SHA-256 digest or ``ausente`` is returned.
    """
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return "ausente"
    except OSError as exc:
        raise MeasurementError(f"no se pudo leer destino {path}: {exc}") from exc
    return hashlib.sha256(data).hexdigest()


def _ticket(repo_root: Path) -> str:
    """Read the ticket projection from the active STATE.md.

    Before: ``repo_root`` is the selected authorized root.
    During: STATE.md is parsed through the bus state dialect.
    After: a ticket string is returned, or ``sin-ticket`` when unavailable.
    """
    state = repo_root / ".agent" / "collaboration" / "STATE.md"
    try:
        projection = parse_state_projection(state.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return "sin-ticket"
    except (OSError, UnicodeError, ValueError) as exc:
        raise MeasurementError(f"no se pudo leer STATE.md: {exc}") from exc
    return (
        projection.ticket
        if isinstance(projection.ticket, str) and projection.ticket
        else "sin-ticket"
    )


def _session_id(explicit: object = None, payload: dict[str, Any] | None = None) -> str:
    """Resolve the session id from the appropriate emission or check source.

    Before: emission may have an option or environment value; checking has a
        decoded envelope carrying session_id.
    During: one shared resolver selects the explicit/env value for emission and
        the envelope value for checking.
    After: a non-empty session string is returned or AdmissionError is raised.
    """
    value = payload.get("session_id") if payload is not None else explicit
    if payload is None and value is None:
        value = os.environ.get("CLAUDE_CODE_SESSION_ID")
    return _text(value, "session_id")


def _private_path(path: Path) -> bool:
    """Classify a normalized path as private Claude memory.

    Before: ``path`` is resolved and absolute.
    During: the shared hook classifier is called without duplicating its rules.
    After: the classifier result is returned.
    """
    try:
        return _is_private_memory(path)
    except Exception:
        return False


def _git_common_dir(root: Path) -> Path | None:
    """Read one tree's absolute Git common directory.

    Before: root may be a Git tree or an ordinary directory.
    During: one byte-preserving rev-parse call is made and decoded strictly.
    After: the resolved common directory is returned, or None when root is not
        a measurable Git tree.
    """
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],  # noqa: S607
            cwd=root,
            capture_output=True,
            check=False,
        )
        if result.returncode != 0:
            return None
        return Path(result.stdout.decode("utf-8").strip()).resolve()
    except (OSError, UnicodeError, RuntimeError, ValueError):
        return None


def _destination_root(repo_root: Path) -> Path | None:
    """Resolve the destination root for private and portable memory alike.

    Before: repo_root is the root selected for the write request.
    During: equal Git common directories identify a motor tree; its principal
        checkout is passed to the paired-destination resolver.
    After: a destination Path is returned without depending on memory privacy.
    """
    motor_common = _git_common_dir(MOTOR_ROOT)
    repo_common = _git_common_dir(repo_root)
    if motor_common is not None and repo_common == motor_common:
        return resolve_paired_destination(motor_common.parent)
    return repo_root


def _archive_files(path: Path) -> list[Path]:
    """List monthly archive files beneath one archive directory.

    Before: ``path`` identifies an archive directory.
    During: only the declared observations filename pattern is selected.
    After: sorted files are returned, or an empty list for an absent directory.
    """
    if not path.exists():
        return []
    if not path.is_dir():
        raise MeasurementError(f"archive no es un directorio: {path}")
    return sorted(item for item in path.glob("observations.*.jsonl") if item.is_file())


def _surface_paths(
    repo_root: Path, file_path: Path, private: bool
) -> tuple[dict[str, Path | None], Path | None]:
    """Build the five inventory routes and the resolved destination.

    Before: the selected root and destination path are normalized.
    During: motor, destino, backlog, completed backlog, and memory routes are
        assembled in the constant's canonical order.
    After: routes and destination root are returned without I/O beyond resolution.
    """
    destino = _destination_root(repo_root)
    memory = (
        file_path.parent / "MEMORY.md"
        if private
        else repo_root / MEMORY_REL / "MEMORY.md"
    )
    return (
        {
            "motor_archive": MOTOR_ROOT / ARCHIVE_REL,
            "destino_archive": destino / ARCHIVE_REL if destino else None,
            "backlog": destino / ".agent" / "collaboration" / "backlog.md"
            if destino
            else None,
            "backlog_done": destino
            / ".agent"
            / "collaboration"
            / "_archive"
            / "backlog_done.md"
            if destino
            else None,
            "memory_index": memory,
        },
        destino,
    )


def _read_memory_index(path: Path) -> int:
    """Count MEMORY.md entries represented by markdown bullet lines.

    Before: ``path`` exists and is a UTF-8 text file.
    During: only lines beginning with ``- `` are counted.
    After: the number of entries is returned; decoding errors are preserved.
    """
    return sum(
        line.startswith("- ") for line in path.read_text(encoding="utf-8").splitlines()
    )


def _read_surface(name: str, path: Path | None) -> tuple[dict[str, Any], list[Path]]:
    """Read one inventory surface and return scan files where applicable.

    Before: ``name`` is one of SURFACES and path may be absent for no destino.
    During: archive/backlog loaders and the MEMORY.md bullet rule are applied.
    After: an inventory record and the readable files for the similarity scan
        are returned, or MeasurementError is raised for an illegible surface.
    """
    if path is None:
        return {"ruta": f"{name}:sin-destino", "estado": "manual", "entradas": 0}, []
    try:
        if name in {"motor_archive", "destino_archive"}:
            files = _archive_files(path)
            if not files:
                return {"ruta": str(path), "estado": "ausente", "entradas": 0}, []
            count = sum(len(load_archive(item)) for item in files)
            return {"ruta": str(path), "estado": "leida", "entradas": count}, files
        if not path.exists():
            return {"ruta": str(path), "estado": "ausente", "entradas": 0}, []
        if not path.is_file():
            raise MeasurementError(f"superficie no es fichero: {path}")
        if name == "backlog":
            count = len(load_backlog(path))
            return {"ruta": str(path), "estado": "leida", "entradas": count}, [path]
        if name == "backlog_done":
            count = len(load_backlog(path))
            return {"ruta": str(path), "estado": "leida", "entradas": count}, [path]
        count = _read_memory_index(path)
        return {"ruta": str(path), "estado": "leida", "entradas": count}, []
    except (OSError, UnicodeError, ValueError, TypeError, RuntimeError) as exc:
        raise MeasurementError(f"superficie ilegible {path}: {exc}") from exc


def _inventory(
    repo_root: Path,
    file_path: Path,
    private: bool,
    allow_manual: bool,
) -> tuple[dict[str, dict[str, Any]], list[Path], list[str]]:
    """Read the five surfaces and degrade failed reads only with manual mode.

    Before: the route and root have already passed request validation.
    During: every SURFACES member is traversed, collecting scan files and manual
        reasons without treating an unreadable file as absent.
    After: inventory, scan files, and reasons are returned.
    """
    paths, destino = _surface_paths(repo_root, file_path, private)
    inventory: dict[str, dict[str, Any]] = {}
    scan_files: list[Path] = []
    reasons: list[str] = []
    if destino is None:
        reasons.append("no hay destino portable resuelto")
    for name in SURFACES:
        if destino is None and name in {"destino_archive", "backlog", "backlog_done"}:
            item = {
                "ruta": f"{name}:sin-destino",
                "estado": "manual",
                "entradas": 0,
            }
            inventory[name] = item
            continue
        try:
            item, files = _read_surface(name, paths[name])
        except MeasurementError as exc:
            if not allow_manual:
                raise
            item = {
                "ruta": str(paths[name]) if paths[name] else "",
                "estado": "manual",
                "entradas": 0,
            }
            reasons.append(str(exc))
            files = []
        inventory[name] = item
        scan_files.extend(files)
    if reasons and not allow_manual:
        raise MeasurementError("; ".join(reasons))
    return inventory, scan_files, reasons


def _mark_scan_surfaces_manual(
    inventory: dict[str, dict[str, Any]], scan_files: list[Path]
) -> None:
    """Mark archive and backlog surfaces consumed by a failed scan as manual.

    Before: inventory routes and the helper's readable input files are known.
    During: each archive/backlog route containing a passed file is downgraded to
        manual with zero measured entries.
    After: the inventory records every surface whose scan could not complete.
    """
    for name in ("motor_archive", "destino_archive", "backlog", "backlog_done"):
        route = inventory[name].get("ruta")
        if not isinstance(route, str) or not route:
            continue
        base = Path(route)
        for item in scan_files:
            try:
                item.resolve().relative_to(base.resolve())
            except (OSError, RuntimeError, ValueError):
                continue
            inventory[name]["estado"] = "manual"
            inventory[name]["entradas"] = 0
            break


def _validate_common(payload: dict[str, Any], private: bool) -> None:  # noqa: C901
    """Validate fields shared by emission and checking exactly once.

    Before: payload is a request or receipt object and private identifies the
        memory class.
    During: decisions, destinations, neighbours, steps, and approval are
        checked against the shared constants.
    After: valid common fields return; any contract violation raises.
    """
    decision = payload.get("decision")
    if decision not in DECISIONS:
        raise AdmissionError("decision no valida")
    destinos = payload.get("destinos")
    if (
        not isinstance(destinos, list)
        or not destinos
        or any(not isinstance(item, str) or not item.strip() for item in destinos)
    ):
        raise AdmissionError("destinos debe ser una lista no vacia de textos")
    vecinos = payload.get("vecinos")
    if not isinstance(vecinos, list):
        raise AdmissionError("vecinos debe ser una lista")
    for index, vecino in enumerate(vecinos):
        if not isinstance(vecino, dict):
            raise AdmissionError(f"vecinos[{index}] no es un objeto")
        for field in ("ruta", "id", "motivo"):
            _text(vecino.get(field), f"vecinos[{index}].{field}")
    approved = payload.get("human_approved")
    if not isinstance(approved, bool):
        raise AdmissionError("human_approved no es booleano")
    if not private and approved is not True:
        raise AdmissionError("human_approved debe ser True en memoria portable")
    steps = payload.get("pasos")
    if not isinstance(steps, dict):
        raise AdmissionError("pasos debe ser un objeto")
    expected = (*STEPS_BEFORE, *STEPS_AFTER)
    if set(steps) != set(expected):
        raise AdmissionError("pasos no contiene exactamente los ocho pasos")
    for step in expected:
        item = steps[step]
        if not isinstance(item, dict):
            raise AdmissionError(f"paso {step} no es un objeto")
        state = item.get("estado")
        if state not in STEP_STATES:
            raise AdmissionError(f"estado invalido en paso {step}")
        reason = item.get("motivo")
        if not isinstance(reason, str):
            raise AdmissionError(f"motivo invalido en paso {step}")
        if state == "no_aplica" and not reason.strip():
            raise AdmissionError(f"paso {step} no_aplica requiere motivo")
        if step in STEPS_BEFORE and state == "pendiente":
            raise AdmissionError(f"paso previo pendiente: {step}")


def _validate_receipt(receipt: object, private: bool) -> dict[str, Any]:  # noqa: C901
    """Validate receipt shape and its shared admission contract.

    Before: receipt is decoded JSON from the route-specific receipt file.
    During: required fields, text fields, inventory shape, and common semantics
        are validated without consulting mutable filesystem state.
    After: a typed dictionary is returned or AdmissionError is raised.
    """
    if not isinstance(receipt, dict):
        raise AdmissionError("el recibo no es un objeto")
    for field in REQUIRED_FIELDS:
        if field not in receipt:
            raise AdmissionError(f"falta campo obligatorio: {field}")
    for field in (
        "id",
        "emisor",
        "emision",
        "caducidad",
        "ticket",
        "session_id",
        "file_path",
        "tool_name",
        "tool_input_resumen",
        "contenido_sha256",
        "destino_antes",
    ):
        _text(receipt.get(field), field)
    _validate_common(receipt, private)
    inventory = receipt.get("inventario")
    if not isinstance(inventory, dict):
        raise AdmissionError("inventario no es un objeto")
    for surface in SURFACES:
        item = inventory.get(surface)
        if not isinstance(item, dict):
            raise AdmissionError(f"falta superficie en inventario: {surface}")
        _text(item.get("ruta"), f"inventario.{surface}.ruta")
        if item.get("estado") not in SURFACE_STATES:
            raise AdmissionError(f"estado invalido en inventario: {surface}")
        entries = item.get("entradas")
        if not isinstance(entries, int) or isinstance(entries, bool) or entries < 0:
            raise AdmissionError(f"entradas invalidas en inventario: {surface}")
    manual = any(item["estado"] == "manual" for item in inventory.values())
    if manual:
        marker = receipt.get("lectura_manual")
        if not isinstance(marker, dict):
            raise AdmissionError("inventario manual sin lectura_manual")
        _text(marker.get("motivo"), "lectura_manual.motivo")
    elif "lectura_manual" in receipt:
        raise AdmissionError("lectura_manual solo vale con una superficie manual")
    return receipt


def _parse_time(value: object, field: str) -> datetime:
    """Parse one timezone-aware ISO-8601 receipt timestamp.

    Before: ``value`` is a receipt timestamp candidate.
    During: ISO parsing and timezone presence are checked.
    After: an aware datetime is returned or AdmissionError is raised.
    """
    text = _text(value, field)
    try:
        result = datetime.fromisoformat(text)
    except ValueError as exc:
        raise AdmissionError(f"{field} no es ISO 8601 valido") from exc
    if result.tzinfo is None or result.utcoffset() is None:
        raise AdmissionError(f"{field} no tiene zona horaria")
    return result


def _receipt_path(repo_root: Path, file_path: Path) -> Path:
    """Return the deterministic receipt path for one resolved destination.

    Before: ``file_path`` is absolute and normalized.
    During: its UTF-8 textual path is hashed and truncated to sixteen hex digits.
    After: the path under the receipt directory is returned.
    """
    digest = hashlib.sha256(str(file_path).encode("utf-8")).hexdigest()[:16]
    return repo_root / RECEIPTS_REL / f"{digest}.json"


def _receipt_bytes(receipt: dict[str, Any]) -> bytes:
    """Serialize a receipt for atomic storage and ledger hashing.

    Before: receipt has passed common validation.
    During: stable UTF-8 JSON with a final newline is produced.
    After: the exact bytes used for the ledger are returned.
    """
    return (json.dumps(receipt, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _write_atomic(path: Path, data: bytes) -> None:
    """Atomically replace a file with bytes in its own directory.

    Before: parent directory exists and the data is complete.
    During: a same-directory temporary file is replaced with os.replace.
    After: readers see either the previous file or the complete new file.
    """
    fd, temporary = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(temporary, path)
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise


def _write_receipt(repo_root: Path, receipt: dict[str, Any]) -> Path:
    """Append the ledger record before atomically writing the receipt.

    Before: receipt content has passed emission validation.
    During: the ignored receipt directory is created, one JSONL ledger line
        records the id and SHA-256, and the receipt is replaced atomically.
    After: the receipt path is returned.
    """
    directory = repo_root / RECEIPTS_REL
    directory.mkdir(parents=True, exist_ok=True)
    path = _receipt_path(repo_root, Path(receipt["file_path"]))
    data = _receipt_bytes(receipt)
    ledger = directory / LEDGER_NAME
    line = _canonical_json(
        {"id": receipt["id"], "sha256": hashlib.sha256(data).hexdigest()}
    ).decode("utf-8")
    with ledger.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(line + "\n")
    _write_atomic(path, data)
    return path


def _registry_has(repo_root: Path, receipt: dict[str, Any], data: bytes) -> bool:
    """Check that the exact receipt bytes have a matching ledger line.

    Before: receipt bytes and a receipt object were read without mutation.
    During: the ignored JSONL ledger is scanned for matching id and digest.
    After: true means the receipt was emitted through the ledger path.
    """
    ledger = repo_root / RECEIPTS_REL / LEDGER_NAME
    expected = hashlib.sha256(data).hexdigest()
    try:
        lines = ledger.read_text(encoding="utf-8").split("\n")
    except (OSError, UnicodeError):
        return False
    for line in lines:
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if (
            isinstance(item, dict)
            and item.get("id") == receipt.get("id")
            and item.get("sha256") == expected
        ):
            return True
    return False


def _run_similarity(candidate: str, scan_files: list[Path]) -> None:
    """Run the similarity helper over readable archives and backlogs.

    Before: candidate text and already-read scan files are available.
    During: a temporary text file is passed to the helper process and its output
        is forwarded verbatim; the temporary file is always deleted.
    After: return code zero means the scan completed; otherwise MeasurementError.
    """
    if not scan_files:
        raise MeasurementError("no hay superficies legibles para el barrido")
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", suffix=".txt", delete=False
        ) as handle:
            temporary = Path(handle.name)
            handle.write(candidate)
        command = [
            sys.executable,
            str(Path(__file__).with_name("find_similar_signals.py")),
            "--text-file",
            str(temporary),
        ]
        for item in scan_files:
            if item.parent.name == "archive":
                command.extend(("--archive", str(item)))
            else:
                command.extend(("--backlog", str(item)))
        result = subprocess.run(  # noqa: S603
            command, capture_output=True, check=False
        )
        if result.stdout:
            sys.stdout.buffer.write(result.stdout)
        if result.stderr:
            sys.stderr.buffer.write(result.stderr)
        if result.returncode != 0:
            raise MeasurementError(f"barrido fallido rc={result.returncode}")
    except OSError as exc:
        raise MeasurementError(f"no se pudo lanzar el barrido: {exc}") from exc
    finally:
        if temporary is not None:
            with contextlib.suppress(OSError):
                temporary.unlink()


def _select_root(repo_root: Path, payload: dict[str, Any], forced: bool) -> Path:
    """Apply the guard's authorized-root selection to a payload.

    Before: payload is decoded and repo_root is the caller's resolved root.
    During: forced roots are retained; otherwise the shared payload/root helpers
        select the first authorized root containing all paths.
    After: one root is returned, with the original root as fail-closed fallback.
    """
    if forced:
        return repo_root
    raw = _canonical_json(payload)
    payload_paths = _payload_paths(raw)
    roots = _authorized_roots(repo_root, payload_paths)
    selected = _select_root_for_paths(roots, payload_paths)
    return selected if selected is not None else repo_root


def _request_paths(tool_input: dict[str, Any]) -> list[Path]:
    """Require exactly one absolute destination in a write request.

    Before: tool_input is an object from a receipt request.
    During: the shared candidate-path extractor is called without a relative cwd.
    After: one normalized absolute path is returned or the request is rejected.
    """
    paths = _candidate_paths(tool_input, {})
    if len(paths) != 1:
        raise AdmissionError("tool_input debe contener exactamente una ruta absoluta")
    return paths


def _request_common(request: object) -> dict[str, Any]:
    """Validate the JSON request envelope before emission.

    Before: request is decoded JSON from --solicitud.
    During: tool fields and the shared decision contract are validated.
    After: the request dictionary is returned for emission.
    """
    if not isinstance(request, dict):
        raise AdmissionError("la solicitud no es un objeto")
    tool_name = _text(request.get("tool_name"), "tool_name")
    tool_input = request.get("tool_input")
    _content_basis(tool_name, tool_input)
    _tool_summary(tool_input)
    _validate_common(request, _private_path(_request_paths(tool_input)[0]))
    manual = request.get("lectura_manual")
    if manual is not None:
        if not isinstance(manual, dict):
            raise AdmissionError("lectura_manual no es un objeto")
        _text(manual.get("motivo"), "lectura_manual.motivo")
    return request


def _emit(request: object, repo_root: Path, session_id: str | None) -> int:
    """Emit one complete receipt after measuring its declared surfaces.

    Before: request, root, and optional session id are available.
    During: path, content, destination, inventory, similarity, timestamps, and
        ledger receipt are assembled and written atomically.
    After: a receipt is stored on success, otherwise no receipt is emitted.
    """
    request_data = _request_common(request)
    session = _session_id(session_id)
    tool_input = request_data["tool_input"]
    file_path = _request_paths(tool_input)[0]
    private = _private_path(file_path)
    manual_requested = "lectura_manual" in request_data
    inventory, scan_files, reasons = _inventory(
        repo_root, file_path, private, manual_requested
    )
    if scan_files:
        try:
            _run_similarity(
                _candidate_text(request_data["tool_name"], tool_input), scan_files
            )
        except MeasurementError as exc:
            _mark_scan_surfaces_manual(inventory, scan_files)
            reasons.append(str(exc))
    elif not reasons:
        raise MeasurementError("no hay superficies legibles para el barrido")
    if reasons and not manual_requested:
        raise MeasurementError("; ".join(reasons))
    if reasons:
        request_data["lectura_manual"] = {
            "motivo": "; ".join(
                filter(None, [request_data["lectura_manual"].get("motivo"), *reasons])
            )
        }
    else:
        request_data.pop("lectura_manual", None)
    now = datetime.now(timezone.utc)
    receipt: dict[str, Any] = {
        "id": f"rec-{uuid.uuid4().hex}",
        "emisor": EMITTER,
        "emision": now.isoformat(),
        "caducidad": (now + LIFETIME).isoformat(),
        "ticket": _ticket(repo_root),
        "session_id": session,
        "file_path": str(file_path),
        "tool_name": request_data["tool_name"],
        "tool_input_resumen": _tool_summary(tool_input),
        "contenido_sha256": _content_sha256(request_data["tool_name"], tool_input),
        "destino_antes": _destination_before(file_path),
        "inventario": inventory,
        "destinos": request_data["destinos"],
        "decision": request_data["decision"],
        "vecinos": request_data["vecinos"],
        "human_approved": request_data["human_approved"],
        "pasos": request_data["pasos"],
    }
    if "lectura_manual" in request_data:
        receipt["lectura_manual"] = request_data["lectura_manual"]
    _validate_receipt(receipt, private)
    path = _write_receipt(repo_root, receipt)
    print(f"[memory-admission] OK: recibo emitido {path}")
    return 0


def _check_one(repo_root: Path, file_path: Path, payload: dict[str, Any]) -> None:  # noqa: C901
    """Verify one route's receipt against the live request and filesystem.

    Before: payload and file_path are selected from a check envelope.
    During: receipt schema, registry, route, session, ticket, content, time, and
        destination bytes are checked without writing.
    After: return means the receipt is currently valid and unconsumed.
    """
    path = _receipt_path(repo_root, file_path)
    try:
        data = path.read_bytes()
        receipt = json.loads(data.decode("utf-8"))
    except FileNotFoundError as exc:
        raise AdmissionError(f"no existe recibo para {file_path}") from exc
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise AdmissionError(f"recibo ilegible para {file_path}") from exc
    private = _private_path(file_path)
    receipt = _validate_receipt(receipt, private)
    received_path = _normalize_path(receipt.get("file_path"))
    if received_path != file_path:
        raise AdmissionError("file_path del recibo no coincide")
    session = _session_id(payload=payload)
    if receipt["session_id"] != session:
        raise AdmissionError("session_id no coincide")
    if receipt["ticket"] != _ticket(repo_root):
        raise AdmissionError("ticket no coincide")
    tool_name = _text(payload.get("tool_name"), "tool_name")
    tool_input = payload.get("tool_input")
    if receipt["tool_name"] != tool_name:
        raise AdmissionError("tool_name no coincide")
    if receipt["contenido_sha256"] != _content_sha256(tool_name, tool_input):
        raise AdmissionError("contenido_sha256 no coincide")
    emitted = _parse_time(receipt["emision"], "emision")
    expiry = _parse_time(receipt["caducidad"], "caducidad")
    if expiry - emitted > LIFETIME or emitted > expiry:
        raise AdmissionError("plazo del recibo no valido")
    now = datetime.now(timezone.utc)
    if not emitted <= now <= expiry:
        raise AdmissionError("recibo fuera de plazo")
    if not _registry_has(repo_root, receipt, data):
        raise AdmissionError("recibo sin linea correspondiente en el registro")
    if receipt["destino_antes"] != _destination_before(file_path):
        raise AdmissionError("destino_antes no coincide")


def _check(payload: object, repo_root: Path, file_path_arg: str | None) -> int:
    """Verify every requested route without creating or changing any artifact.

    Before: payload is the JSON envelope supplied on stdin.
    During: file-path selection is constrained to envelope candidates and each
        selected receipt is checked independently.
    After: rc 0 means every selected receipt is valid; rc 4 means rejection.
    """
    if not isinstance(payload, dict):
        raise AdmissionError("el sobre no es un objeto")
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        raise AdmissionError("tool_input falta o no es objeto")
    candidates = _candidate_paths(tool_input, payload)
    if not candidates:
        raise AdmissionError("el sobre no contiene una ruta de destino")
    if file_path_arg is not None:
        selected = _normalize_path(file_path_arg)
        if selected is None or selected not in candidates:
            raise AdmissionError("--file-path no pertenece al sobre")
        candidates = [selected]
    for candidate in candidates:
        _check_one(repo_root, candidate, payload)
    print("[memory-admission] OK: recibo valido")
    return 0


def _git_bytes(root: Path, *args: str) -> tuple[int, bytes, bytes]:
    """Run one git command with byte-preserving output.

    Before: root is a candidate Git tree and args are fixed command tokens.
    During: stdout and stderr remain bytes for strict UTF-8 decoding by callers.
    After: return code and both byte streams are returned without a traceback.
    """
    result = subprocess.run(  # noqa: S603
        ["git", *args],  # noqa: S607
        cwd=root,
        capture_output=True,
        check=False,
    )
    return result.returncode, result.stdout, result.stderr


def _git_text(data: bytes, label: str) -> str:
    """Decode git output strictly as UTF-8.

    Before: data is stdout or stderr from a git process.
    During: decoding rejects malformed bytes rather than replacing them.
    After: text is returned or ArchiveError identifies the operation.
    """
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ArchiveError(f"git {label}: salida no es UTF-8") from exc


def _archive_root(root: Path) -> tuple[Path, Path]:
    """Normalize a Git invocation to its real top-level and common directory.

    Before: root may be a subdirectory or worktree path.
    During: one rev-parse call asks for absolute top-level and common-dir paths.
    After: both normalized Paths are returned, or ArchiveError is raised.
    """
    rc, stdout, stderr = _git_bytes(
        root,
        "rev-parse",
        "--path-format=absolute",
        "--show-toplevel",
        "--git-common-dir",
    )
    if rc != 0:
        raise ArchiveError(
            f"git rev-parse: {_git_text(stderr, 'rev-parse').strip()[:200]}"
        )
    lines = _git_text(stdout, "rev-parse").split("\n")
    values = [line.strip() for line in lines if line.strip()]
    if len(values) < 2:
        raise ArchiveError("git rev-parse: faltan raiz y git-common-dir")
    return Path(values[0]).resolve(), Path(values[1]).resolve()


def _archive_name(path: str) -> bool:
    """Identify one monthly observations archive path.

    Before: path is a Git relative path.
    During: its final component is matched against the portable archive pattern.
    After: true only for observations.YYYY-MM.jsonl-style files.
    """
    return Path(path).name.startswith("observations.") and Path(path).name.endswith(
        ".jsonl"
    )


def _strict_ids(data: bytes, label: str) -> set[str]:
    """Read staged or committed archive bytes strictly, line by line.

    Before: data is one observations archive from Git.
    During: UTF-8 and JSON object validity are required; blank lines are ignored.
    After: stable ids are returned, or ArchiveError marks the archive unmeasured.
    """
    text = _git_text(data, label)
    found: set[str] = set()
    for number, line in enumerate(text.split("\n"), start=1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ArchiveError(f"{label}:{number}: JSON invalido") from exc
        if not isinstance(record, dict):
            raise ArchiveError(f"{label}:{number}: no es un objeto")
        found.add(generate_stable_id(record))
    return found


def _git_archive_ids(root: Path, revision: str) -> set[str]:
    """Read archive ids from the index or one committed revision.

    Before: revision is empty for the index or a valid Git revision.
    During: NUL-delimited path listings and byte contents are decoded strictly.
    After: all ids in matching archive files are returned.
    """
    if revision:
        args = ("ls-tree", "-r", "-z", "--name-only", revision, "--", ARCHIVE_REL)
    else:
        args = ("ls-files", "-z", "--cached", "--", ARCHIVE_REL)
    rc, stdout, stderr = _git_bytes(root, *args)
    if rc != 0:
        raise ArchiveError(f"git {args[0]}: {_git_text(stderr, args[0]).strip()[:200]}")
    text = _git_text(stdout, args[0])
    found: set[str] = set()
    for path in text.split("\x00"):
        if not path or not _archive_name(path):
            continue
        spec = f"{revision}:{path}" if revision else f":{path}"
        rc, content, stderr = _git_bytes(root, "show", spec)
        if rc != 0:
            raise ArchiveError(f"git show: {_git_text(stderr, 'show').strip()[:200]}")
        found |= _strict_ids(content, path)
    return found


def _live_roots(root: Path, common: Path) -> list[Path]:
    """Enumerate this tree, the principal tree, and registered worktrees.

    Before: root and the already measured Git common directory are available.
    During: worktree gitdir pointers are read directly, never via worktree list.
    After: ordered unique candidate roots are returned.
    """
    roots: list[Path] = []
    for candidate in (root, common.parent):
        resolved = candidate.resolve()
        if resolved not in roots:
            roots.append(resolved)
    pointers = common / "worktrees"
    if pointers.is_dir():
        for pointer in sorted(pointers.glob("*/gitdir")):
            try:
                gitdir = Path(pointer.read_bytes().decode("utf-8").strip())
                candidate = gitdir.parent.resolve()
            except (OSError, UnicodeError, RuntimeError, ValueError):
                continue
            if candidate not in roots:
                roots.append(candidate)
    return roots


def _live_ids(path: Path) -> set[str]:
    """Read a live observations file tolerating concurrent partial lines.

    Before: path points to observations.jsonl or one of its backups.
    During: malformed or non-object lines are skipped while valid records count.
    After: generated and explicit ids from valid object lines are returned.
    """
    try:
        lines = path.read_bytes().split(b"\n")
    except OSError:
        return set()
    found: set[str] = set()
    for raw_line in lines:
        try:
            line = raw_line.decode("utf-8")
        except UnicodeDecodeError:
            continue
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict):
            found.add(generate_stable_id(record))
    return found


def _archive_unproven(root: Path, common: Path) -> list[str]:  # noqa: C901
    """Calculate staged archive ids lacking a live observations origin.

    Before: root is a normalized Git tree with a common directory.
    During: staged ids are reduced by HEAD and incoming refs, then live roots
        are searched in order and the search stops as soon as all ids are found.
    After: sorted unproven ids are returned, or ArchiveError is raised.
    """
    new = _git_archive_ids(root, "")
    if new:
        rc, _stdout, stderr = _git_bytes(root, "rev-parse", "-q", "--verify", "HEAD")
        if rc == 0:
            new -= _git_archive_ids(root, "HEAD")
        elif rc != 1:
            raise ArchiveError(
                f"git rev-parse HEAD: {_git_text(stderr, 'HEAD').strip()[:200]}"
            )
    for name in INCOMING:
        if not new:
            break
        rc, _stdout, stderr = _git_bytes(root, "rev-parse", "-q", "--verify", name)
        if rc == 0:
            new -= _git_archive_ids(root, name)
        elif rc != 1:
            raise ArchiveError(
                f"git rev-parse {name}: {_git_text(stderr, name).strip()[:200]}"
            )
    for place in _live_roots(root, common) if new else ():
        memory = place / MEMORY_REL
        candidates = [
            memory / "observations.jsonl",
            *sorted(memory.glob("observations.jsonl.bak.*")),
        ]
        for live in candidates:
            if live.is_file():
                new -= _live_ids(live)
                if not new:
                    break
        if not new:
            break
    return sorted(new)


def _archive_staged(root: Path) -> int:
    """Guard staged archive entries against missing observations origins.

    Before: root may be a subdirectory of a Git tree.
    During: the staged archive shortcut and strict staged/revision reads are
        applied, then live observations are searched without any writes.
    After: rc 0 is clean, rc 4 names unproven ids, and rc 1 is unmeasured.
    """
    try:
        normalized, common = _archive_root(root)
        rc, _stdout, stderr = _git_bytes(
            normalized, "diff", "--cached", "--quiet", "--", ARCHIVE_REL
        )
        if rc == 0:
            print("[memory-admission] OK: no hay archive preparado")
            return 0
        if rc != 1:
            raise ArchiveError(
                f"git diff --cached: {_git_text(stderr, 'diff').strip()[:200]}"
            )
        missing = _archive_unproven(normalized, common)
    except (ArchiveError, OSError, RuntimeError, ValueError) as exc:
        return _failure(f"NO MEDIDO: {exc}", 1)
    if not missing:
        print("[memory-admission] OK: ninguna leccion nueva sin origen en el archive")
        return 0
    for item in missing:
        print(
            f"[memory-admission] SIN ORIGEN: {item} esta en el archive y en ningun "
            "observations.jsonl",
            file=sys.stderr,
        )
    print(
        "[memory-admission] No se escribe a mano: append_observations y despues "
        "reconcile_portable_memory.py --promote-id (prompts/memory_upload.md, "
        "pasos 2 y 3). Repite: python scripts/check_memory_admission.py "
        "--archive-staged",
        file=sys.stderr,
    )
    return 4


def _parser() -> argparse.ArgumentParser:
    """Build the command-line parser for the three exclusive modes.

    Before: no command-line state has been parsed.
    During: mode, root, session, and route options are declared.
    After: an argparse parser is returned to main.
    """
    parser = argparse.ArgumentParser(description="Comprueba admision de memoria")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--emit", action="store_true")
    modes.add_argument("--check", action="store_true")
    modes.add_argument("--archive-staged", action="store_true")
    parser.add_argument("--solicitud", type=Path)
    parser.add_argument("--repo-root", type=Path)
    parser.add_argument("--session-id")
    parser.add_argument("--file-path")
    return parser


def _load_json(path: Path | None, data: bytes | None = None) -> object:
    """Decode a JSON request from a file or stdin bytes.

    Before: exactly one source is supplied by the caller.
    During: UTF-8 decoding and JSON parsing remain strict.
    After: decoded JSON is returned or AdmissionError is raised.
    """
    try:
        raw = path.read_bytes() if path is not None else data
        if raw is None:
            raise AdmissionError("no hay JSON de entrada")
        return json.loads(raw.decode("utf-8"))
    except AdmissionError:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise AdmissionError(f"JSON invalido: {exc}") from exc


def main(argv: list[str] | None = None) -> int:  # noqa: C901
    """Dispatch emission, checking, or staged archive admission.

    Before: argv or sys.argv and, for check, JSON stdin are available.
    During: invalid requests are contained and converted into stable return codes.
    After: exactly one mode result is returned without a traceback.
    """
    parser = _parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return 0 if exc.code == 0 else 4
    modes = sum((args.emit, args.check, args.archive_staged))
    if modes != 1:
        return _failure("elige exactamente uno de --emit, --check o --archive-staged")
    if args.file_path is not None and not args.check:
        return _failure("--file-path solo se admite con --check")
    if args.emit and args.solicitud is None:
        return _failure("--emit requiere --solicitud")
    if not args.emit and args.solicitud is not None:
        return _failure("--solicitud solo se admite con --emit")
    try:
        if args.archive_staged:
            root = (args.repo_root or Path.cwd()).resolve()
            return _archive_staged(root)
        forced_root = args.repo_root is not None
        root = (args.repo_root or resolve_repo_root()).resolve()
        if args.emit:
            request = _load_json(args.solicitud)
            if not isinstance(request, dict):
                raise AdmissionError("la solicitud no es un objeto")
            root = _select_root(
                root,
                {
                    "tool_name": request.get("tool_name"),
                    "tool_input": request.get("tool_input"),
                },
                forced_root,
            )
            return _emit(request, root, args.session_id)
        raw = sys.stdin.buffer.read()
        payload = _load_json(None, raw)
        if not isinstance(payload, dict):
            raise AdmissionError("el sobre no es un objeto")
        root = _select_root(root, payload, forced_root)
        return _check(payload, root, args.file_path)
    except MeasurementError as exc:
        return _failure(f"NO MEDIDO: {exc}", 1)
    except AdmissionError as exc:
        return _failure(str(exc), 4)
    except (OSError, UnicodeError, ValueError, TypeError, RuntimeError) as exc:
        return _failure(f"NO MEDIDO: {exc}", 1)


if __name__ == "__main__":
    raise SystemExit(main())
