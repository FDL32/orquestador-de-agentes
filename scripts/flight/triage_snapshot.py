#!/usr/bin/env python3
"""Pin, verify, and audit the motor snapshot used by a design triage session.

Before: ``pin`` records one immutable motor HEAD, while ``verify`` receives
that pin and a JSON artifact declaring ``state_at_triage.motor``. During: all
Git reads use ``shell=False`` and only the explicit pin or receipt paths may be
written. After: return 0 for coherent state, 1 for a seal conflict, and 2 for
an input, Git, or I/O measurement error.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


PIN_SCHEMA = "triage-snapshot-pin/v1"
RECEIPT_SCHEMA = "triage-snapshot-seal/v1"
SHA40_RE = re.compile(r"^[0-9a-f]{40}$")


class SnapshotError(Exception):
    """An expected fail-closed error with a stable human-readable message."""


def _utc_now() -> str:
    """Before: no input is required. During: read the current UTC clock.

    After: return an ISO-8601 timestamp with a literal ``Z`` suffix.
    """
    return (
        datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    )


def _git(motor_root: Path, *arguments: str) -> tuple[str, str]:
    """Before: receive a candidate motor root and Git arguments. During: run Git.

    After: return stripped stdout and stderr, or raise a fail-closed error when
    Git cannot execute or returns a non-zero status.
    """
    try:
        result = subprocess.run(  # noqa: S603
            ["git", "-C", str(motor_root), *arguments],  # noqa: S607
            capture_output=True,
            text=True,
            check=False,
            shell=False,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise SnapshotError(f"git no disponible: {exc}") from exc
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or "sin diagnostico"
        raise SnapshotError(f"git fallo ({result.returncode}): {detail}")
    return result.stdout.strip(), result.stderr.strip()


def _full_head(motor_root: Path) -> tuple[str, str]:
    """Before: receive a Git motor root. During: read HEAD and branch.

    After: return a lowercase 40-hex HEAD and its branch name, or fail closed.
    """
    head, _ = _git(motor_root, "rev-parse", "HEAD")
    branch, _ = _git(motor_root, "rev-parse", "--abbrev-ref", "HEAD")
    if not SHA40_RE.fullmatch(head):
        raise SnapshotError(f"HEAD no es un SHA de 40 hex: {head!r}")
    if not branch:
        raise SnapshotError("la rama de HEAD esta vacia")
    return head, branch


def _json_bytes(payload: dict[str, Any]) -> bytes:
    """Before: receive a JSON object. During: serialize it as portable JSON.

    After: return UTF-8 bytes with one LF terminator and no platform newline.
    """
    return (json.dumps(payload, ensure_ascii=True) + "\n").encode("utf-8")


def _write_exclusive(path: Path, payload: dict[str, Any]) -> None:
    """Before: receive a new pin path and payload. During: create it with ``xb``.

    After: the pin is byte-complete, or any partial file created by this call is
    removed before the original error is raised.
    """
    data = _json_bytes(payload)
    created = False
    try:
        with path.open("xb") as handle:
            created = True
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    except FileExistsError:
        raise SnapshotError("PIN_YA_EXISTE") from None
    except (OSError, UnicodeError) as exc:
        if created:
            with contextlib.suppress(OSError):
                path.unlink()
        raise SnapshotError(f"no se pudo escribir el pin: {exc}") from exc


def _write_atomic(path: Path, payload: dict[str, Any]) -> None:
    """Before: receive an explicit receipt path and JSON payload. During: write.

    After: replace the receipt atomically from a temporary file in its own
    directory, cleaning that temporary file if the operation fails.
    """
    data = _json_bytes(payload)
    temporary: Path | None = None
    try:
        file_descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
        )
        temporary = Path(temporary_name)
        with os.fdopen(file_descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        temporary = None
    except (OSError, UnicodeError) as exc:
        if temporary is not None:
            with contextlib.suppress(OSError):
                temporary.unlink()
        raise SnapshotError(f"no se pudo escribir el recibo: {exc}") from exc


def _read_object(path: Path, *, encoding: str, label: str) -> dict[str, Any]:
    """Before: receive a JSON path and its permitted encoding. During: parse.

    After: return an object root, or raise a fail-closed error naming the input.
    """
    try:
        raw = path.read_text(encoding=encoding)
        value = json.loads(raw)
    except FileNotFoundError as exc:
        raise SnapshotError(f"{label} ausente: {path}") from exc
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise SnapshotError(f"{label} ilegible o JSON invalido: {exc}") from exc
    if not isinstance(value, dict):
        raise SnapshotError(f"{label} invalido: la raiz no es un objeto")
    return value


def _read_pin(path: Path) -> dict[str, Any]:
    """Before: receive a pin path. During: read and validate its schema fields.

    After: return a valid pin object with a lowercase complete motor SHA.
    """
    value = _read_object(path, encoding="utf-8", label="pin")
    if value.get("schema") != PIN_SCHEMA:
        raise SnapshotError(f"pin invalido: schema debe ser {PIN_SCHEMA}")
    head = value.get("motor_head")
    if not isinstance(head, str) or not SHA40_RE.fullmatch(head):
        raise SnapshotError("pin invalido: motor_head debe ser SHA de 40 hex")
    return value


def _read_artifact(path: Path) -> tuple[dict[str, Any], str]:
    """Before: receive a triage artifact path. During: parse BOM-tolerant JSON.

    After: return the object and its non-empty declared motor revision.
    """
    value = _read_object(path, encoding="utf-8-sig", label="artefacto")
    state = value.get("state_at_triage")
    declared = state.get("motor") if isinstance(state, dict) else None
    if not isinstance(declared, str) or not declared.strip():
        raise SnapshotError(
            "artefacto invalido: state_at_triage.motor debe ser una cadena no vacia"
        )
    return value, declared


def _read_receipt(path: Path) -> dict[str, Any]:
    """Before: receive a receipt path. During: read strict UTF-8 JSON fields.

    After: return an object whose required receipt fields are non-empty strings.
    """
    value = _read_object(path, encoding="utf-8", label="recibo")
    required = ("schema", "motor_head", "artifact_name", "artifact_sha256", "sealed_at")
    invalid = [
        field
        for field in required
        if not isinstance(value.get(field), str) or not value[field].strip()
    ]
    if invalid:
        raise SnapshotError(f"recibo invalido: campos no cadena/no vacios: {invalid}")
    return value


def _resolve_commit(motor_root: Path, declared: str, label: str) -> str:
    """Before: receive a Git root and a revision expression. During: resolve it.

    After: return Git's complete lowercase commit SHA or raise rc-2 evidence.
    """
    resolved, _ = _git(motor_root, "rev-parse", "--verify", f"{declared}^{{commit}}")
    if not SHA40_RE.fullmatch(resolved):
        raise SnapshotError(f"{label} no resuelve a SHA de 40 hex: {declared!r}")
    return resolved


def _finish(
    json_mode: bool,
    status: str,
    message: str,
    return_code: int,
    details: dict[str, Any] | None = None,
) -> int:
    """Before: receive one CLI result. During: emit one human or JSON object.

    After: return the supplied process code without producing extra output.
    """
    payload: dict[str, Any] = {"status": status, "message": message}
    if details:
        payload.update(details)
    if json_mode:
        print(json.dumps(payload, ensure_ascii=True))
    else:
        print(f"[triage-snapshot] {message}")
    return return_code


def _pin_command(args: argparse.Namespace) -> int:
    """Before: receive parsed pin arguments. During: capture and write once.

    After: return rc 0, rc 1 for an existing pin, or rc 2 for measurement/I/O.
    """
    try:
        motor_root = Path(args.motor_root).resolve()
        pin_path = Path(args.pin).resolve()
        head, branch = _full_head(motor_root)
        payload = {
            "schema": PIN_SCHEMA,
            "motor_head": head,
            "motor_branch": branch,
            "captured_at": _utc_now(),
        }
        _write_exclusive(pin_path, payload)
    except SnapshotError as exc:
        code = 1 if str(exc) == "PIN_YA_EXISTE" else 2
        return _finish(
            args.json, "PIN_YA_EXISTE" if code == 1 else "ERROR", str(exc), code
        )
    return _finish(args.json, "OK PIN", "OK PIN", 0, payload)


def _verify_command(args: argparse.Namespace) -> int:
    """Before: receive parsed pin/artefact arguments. During: perform CAS verify.

    After: return rc 0 only for an atomic seal, rc 1 for a refusal, or rc 2 for
    an invalid measurement or failed receipt write.
    """
    motor_root = Path(args.motor_root).resolve()
    pin_path = Path(args.pin).resolve()
    artifact_path = Path(args.artifact).resolve()
    receipt_path = Path(args.receipt).resolve() if args.receipt else None
    if receipt_path in {pin_path, artifact_path}:
        return _finish(
            args.json,
            "ERROR",
            "el recibo no puede sobrescribir el pin ni el artefacto",
            2,
        )
    try:
        pin = _read_pin(pin_path)
        _, declared = _read_artifact(artifact_path)
        pin_resolved = _resolve_commit(motor_root, pin["motor_head"], "pin.motor_head")
        artifact_resolved = _resolve_commit(
            motor_root, declared, "state_at_triage.motor"
        )
        current_head, _ = _full_head(motor_root)
    except SnapshotError as exc:
        return _finish(args.json, "ERROR", str(exc), 2)

    if current_head != pin_resolved:
        try:
            changed, _ = _git(
                motor_root, "diff", "--name-only", f"{pin_resolved}..{current_head}"
            )
            diff = changed.splitlines() or ["(sin ficheros cambiados)"]
        except SnapshotError as exc:
            diff = [f"(diff no disponible: {exc})"]
        message = (
            "SEAL_REFUSED HEAD_MOVIDO; "
            f"pin.motor_head={pin['motor_head']}; HEAD_actual={current_head}; "
            f"state_at_triage.motor={declared} (resuelto={artifact_resolved}); "
            f"diff={diff}; NO sellar ni registrar; descartar pin; "
            "nuevo pin en ruta nueva; re-ejecutar probes; re-sellar"
        )
        return _finish(
            args.json,
            "SEAL_REFUSED HEAD_MOVIDO",
            message,
            1,
            {"pin_head": pin["motor_head"], "head_actual": current_head, "diff": diff},
        )

    if artifact_resolved != pin_resolved:
        message = (
            "SEAL_REFUSED ARTIFACT_SHA_DISTINTO_DEL_PIN; "
            f"pin_resuelto={pin_resolved}; artifact_resuelto={artifact_resolved}; "
            f"state_at_triage.motor={declared}"
        )
        return _finish(
            args.json,
            "SEAL_REFUSED ARTIFACT_SHA_DISTINTO_DEL_PIN",
            message,
            1,
            {"pin_resolved": pin_resolved, "artifact_resolved": artifact_resolved},
        )

    if receipt_path is not None:
        try:
            receipt = {
                "schema": RECEIPT_SCHEMA,
                "motor_head": pin["motor_head"],
                "artifact_name": artifact_path.name,
                "artifact_sha256": hashlib.sha256(
                    artifact_path.read_bytes()
                ).hexdigest(),
                "sealed_at": _utc_now(),
            }
            _write_atomic(receipt_path, receipt)
        except (OSError, SnapshotError) as exc:
            return _finish(args.json, "ERROR", f"recibo: {exc}", 2)
    return _finish(args.json, "OK ATOMICO", "OK ATOMICO", 0)


def _audit_command(args: argparse.Namespace) -> int:
    """Before: receive a previously sealed pin, artifact, and receipt. During:
    validate their immutable chain without reading current HEAD. After: return
    rc 0, rc 1 for the first ordered discrepancy, or rc 2 for invalid inputs.
    """
    motor_root = Path(args.motor_root).resolve()
    pin_path = Path(args.pin).resolve()
    artifact_path = Path(args.artifact).resolve()
    receipt_path = Path(args.receipt).resolve()
    try:
        pin = _read_pin(pin_path)
        _, declared = _read_artifact(artifact_path)
        receipt = _read_receipt(receipt_path)
        pin_resolved = _resolve_commit(motor_root, pin["motor_head"], "pin.motor_head")
        artifact_resolved = _resolve_commit(
            motor_root, declared, "state_at_triage.motor"
        )
        artifact_hash = hashlib.sha256(artifact_path.read_bytes()).hexdigest()
    except (OSError, SnapshotError) as exc:
        return _finish(args.json, "ERROR", str(exc), 2)

    checks = (
        (
            receipt["schema"] != RECEIPT_SCHEMA,
            "schema",
            RECEIPT_SCHEMA,
            receipt["schema"],
        ),
        (
            artifact_resolved != pin_resolved,
            "state_at_triage.motor",
            pin_resolved,
            artifact_resolved,
        ),
        (
            receipt["motor_head"] != pin["motor_head"],
            "motor_head",
            pin["motor_head"],
            receipt["motor_head"],
        ),
        (
            receipt["artifact_name"] != artifact_path.name,
            "artifact_name",
            artifact_path.name,
            receipt["artifact_name"],
        ),
        (
            receipt["artifact_sha256"] != artifact_hash,
            "artifact_sha256",
            artifact_hash,
            receipt["artifact_sha256"],
        ),
    )
    for failed, field, expected, received in checks:
        if failed:
            message = (
                f"AUDIT_MISMATCH {field}; esperado={expected}; recibido={received}"
            )
            return _finish(args.json, f"AUDIT_MISMATCH {field}", message, 1)
    return _finish(args.json, "OK AUDIT", "OK AUDIT", 0)


def _parser() -> argparse.ArgumentParser:
    """Before: no state is required. During: construct the CLI parser.

    After: return a parser supporting the three snapshot subcommands and JSON
    output before or after a subcommand.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", default=False)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("pin", "verify", "audit"):
        command = commands.add_parser(name)
        command.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
        command.add_argument("--motor-root", required=True)
        command.add_argument("--pin", required=True)
        if name in {"verify", "audit"}:
            command.add_argument("--artifact", required=True)
        if name == "verify":
            command.add_argument("--receipt")
        if name == "audit":
            command.add_argument("--receipt", required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    """Before: receive optional CLI arguments. During: dispatch one command.

    After: return the documented rc without leaking a traceback for expected
    input, Git, JSON, or filesystem failures.
    """
    parser = _parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2
    if args.command == "pin":
        return _pin_command(args)
    if args.command == "verify":
        return _verify_command(args)
    return _audit_command(args)


if __name__ == "__main__":
    raise SystemExit(main())
