"""Load and validate temporary human declarations for closeout phases.

Before: a pipeline may contain one canonical declaration artifact for a guarded
    phase when its automatic guard is unavailable.
During: resolve the artifact below that pipeline, validate every authority
    field, phase-specific fields, and the canonical SHA-256 without mutating the
    repository.
After: return an explicit result whose metadata can be copied into a receipt;
    an invalid or missing artifact never represents a satisfied phase.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import UUID


SCHEMA = "pipeline-phase-declaration-v1"
PHASE_GUARDS = {
    "K": "check_retro_p13.py",
    "L2": "check_pipeline_residues.py",
    "PS0b-role": "check_manager_role_for_suite.py",
    "PS-ensayo": "check_presuite.py",
}
SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
MARKER_IDS = {"tbd", "todo", "unknown", "none", "null"}
PS0B_ROLE_PHASE = "PS0b-role"
PS_ENSAYO_PHASE = "PS-ensayo"
PS0B_ROLE_REPO = "destino"
PS0B_ROLE_SCOPE = "PS0b-role"
PS0B_ROLE_MESSAGE_IDS = frozenset(
    {
        "6f9da5e3-455c-41de-a4f2-09317e3ef1d7",
        "f6a65a82-6739-4a61-8fe5-d2847d4e1ad0",
    }
)


@dataclass(frozen=True)
class DeclarationResult:
    """Result of one declaration load, including the actual artifact path."""

    ok: bool
    reason: str
    path: Path
    data: dict[str, Any] | None = None

    @property
    def metadata(self) -> dict[str, Any] | None:
        """Return receipt metadata only after the declaration validated."""

        if not self.ok or self.data is None:
            return None
        metadata = {
            "artifact_path": str(self.path),
            "sha256": self.data["sha256"],
            "user_message_id": self.data["user_message_id"],
            "expires_at": self.data["expires_at"],
            "pipeline_id": self.data["pipeline_id"],
            "phase": self.data["phase"],
            "target_guard": self.data["target_guard"],
            "target_sha": self.data["target_sha"],
        }
        if self.data["phase"] == PS0B_ROLE_PHASE:
            metadata.update(
                {
                    "repo": self.data["repo"],
                    "scope": self.data["scope"],
                }
            )
        return metadata


def _state_dir(project_root: Path, pipeline_id: str) -> Path:
    """Resolve the destination-owned directory without creating it."""

    return project_root / ".agent" / "runtime" / "pipeline_close" / pipeline_id


def _artifact_path(
    project_root: Path,
    pipeline_id: str,
    phase: str,
    supplied: str | Path | None,
) -> tuple[Path, str | None]:
    """Resolve the canonical artifact and reject paths outside its directory."""

    runtime_root = (
        project_root.resolve() / ".agent" / "runtime" / "pipeline_close"
    ).resolve()
    pipeline_dir = _state_dir(project_root.resolve(), pipeline_id).resolve()
    declarations_dir = pipeline_dir / "declarations"
    expected = declarations_dir / f"{phase}.json"
    try:
        pipeline_dir.relative_to(runtime_root)
    except ValueError:
        return expected, "ruta fuera de la carpeta del pipeline"
    candidate = Path(supplied) if supplied is not None else expected
    try:
        resolved = candidate.resolve()
        resolved.relative_to(declarations_dir.resolve())
    except (OSError, ValueError):
        return expected.resolve(), "ruta fuera de la carpeta del pipeline"
    if resolved != expected.resolve():
        return resolved, "ruta fuera de la carpeta del pipeline"
    return resolved, None


def _canonical_bytes(data: dict[str, Any]) -> bytes:
    """Serialize the declaration deterministically without its own hash."""

    payload = dict(data)
    payload.pop("sha256", None)
    return json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def _parse_expiry(value: Any, now: datetime) -> str | None:
    """Validate UTC ISO-8601 expiry and return a typed field error."""

    if not isinstance(value, str) or not value.strip():
        return "expiry ausente"
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return "expiry no es ISO-8601"
    if parsed.tzinfo is None or parsed.utcoffset() != timezone.utc.utcoffset(parsed):
        return "expiry no esta expresada en UTC"
    if parsed <= now:
        return "expiry expirado"
    return None


def _validate_uuid(value: Any) -> str | None:
    """Validate a real UUID and reject obvious placeholder authorities."""

    if not isinstance(value, str) or value.strip().lower() in MARKER_IDS:
        return "uuid ausente o marcador"
    try:
        parsed = UUID(value)
    except (ValueError, AttributeError, TypeError):
        return "uuid invalido"
    if parsed.int == 0:
        return "uuid ausente o marcador"
    return None


def load_and_validate(  # noqa: C901
    project_root: str | Path,
    pipeline_id: str,
    phase: str,
    target_sha: str,
    *,
    artifact_path: str | Path | None = None,
    now: datetime | None = None,
) -> DeclarationResult:
    """Load and validate one canonical closeout declaration.

    Before: caller supplies the project, pipeline, phase, and current motor SHA.
    During: validate location, JSON, schema, authority fields, expiry, and hash.
    After: return explicit field-specific failure or validated receipt metadata.
    """

    root = Path(project_root).resolve()
    phase_guard = PHASE_GUARDS.get(phase)
    path = _state_dir(root, pipeline_id) / "declarations" / f"{phase}.json"
    if phase_guard is None:
        return DeclarationResult(False, "phase incorrecta", path.resolve())
    path, path_error = _artifact_path(root, pipeline_id, phase, artifact_path)
    if path_error:
        return DeclarationResult(False, path_error, path)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return DeclarationResult(False, "json ausente", path)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        return DeclarationResult(False, f"json ilegible: {type(exc).__name__}", path)
    if not isinstance(raw, dict):
        return DeclarationResult(False, "json invalido: raiz no es objeto", path)

    required = (
        "schema",
        "pipeline_id",
        "phase",
        "verdict",
        "target_guard",
        "target_sha",
        "reason",
        "user_message_id",
        "expires_at",
        "sha256",
    )
    if phase == PS0B_ROLE_PHASE:
        required += ("repo", "scope")
    if phase == PS_ENSAYO_PHASE:
        required += ("failed_test_ids",)
    for field in required:
        if field not in raw:
            label = "hash" if field == "sha256" else field
            return DeclarationResult(False, f"{label} ausente", path, raw)
    if raw["schema"] != SCHEMA:
        return DeclarationResult(False, "schema incorrecto", path, raw)
    if raw["pipeline_id"] != pipeline_id:
        return DeclarationResult(False, "pipeline incorrecto", path, raw)
    if raw["phase"] != phase:
        return DeclarationResult(False, "phase incorrecta", path, raw)
    if raw["verdict"] != "DECLARADO":
        return DeclarationResult(False, "verdict incorrecto", path, raw)
    if raw["target_guard"] != phase_guard:
        return DeclarationResult(False, "guard incorrecto", path, raw)
    if not isinstance(target_sha, str) or not SHA_RE.fullmatch(target_sha):
        return DeclarationResult(False, "sha objetivo esperado invalido", path, raw)
    if raw["target_sha"] != target_sha:
        return DeclarationResult(False, "sha objetivo distinto", path, raw)
    if not isinstance(raw["reason"], str) or not raw["reason"].strip():
        return DeclarationResult(False, "reason ausente", path, raw)
    uuid_error = _validate_uuid(raw["user_message_id"])
    if uuid_error:
        return DeclarationResult(False, uuid_error, path, raw)
    if phase == PS0B_ROLE_PHASE:
        if raw["repo"] != PS0B_ROLE_REPO:
            return DeclarationResult(False, "repo incorrecto", path, raw)
        if raw["scope"] != PS0B_ROLE_SCOPE:
            return DeclarationResult(False, "scope incorrecto", path, raw)
        if raw["user_message_id"] not in PS0B_ROLE_MESSAGE_IDS:
            return DeclarationResult(False, "user_message_id no autorizado", path, raw)
    if phase == PS_ENSAYO_PHASE:
        failed_test_ids = raw["failed_test_ids"]
        if (
            not isinstance(failed_test_ids, list)
            or not failed_test_ids
            or any(
                not isinstance(test_id, str) or not test_id.strip()
                for test_id in failed_test_ids
            )
        ):
            return DeclarationResult(
                False,
                "failed_test_ids debe ser una lista no vacia de cadenas no vacias",
                path,
                raw,
            )
    expiry_error = _parse_expiry(raw["expires_at"], now or datetime.now(timezone.utc))
    if expiry_error:
        return DeclarationResult(False, expiry_error, path, raw)
    if not isinstance(raw["sha256"], str) or not HEX64_RE.fullmatch(raw["sha256"]):
        return DeclarationResult(False, "hash formato invalido", path, raw)
    actual_hash = hashlib.sha256(_canonical_bytes(raw)).hexdigest()
    if raw["sha256"].lower() != actual_hash:
        return DeclarationResult(False, "hash no coincide", path, raw)
    return DeclarationResult(True, "declaracion valida", path, raw)
