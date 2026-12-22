"""Read-only L1 guard for the producer registry.

Before: the motor, destination and pipeline identity are supplied by the
canonical close-pipeline caller.
During: validate the versioned registry, resolve every citation against a
pre-flight baseline, reuse the read-only inventory scanner against a start
photo captured by the separate ``snapshot-start`` subcommand, and inspect
newly added scripts for unregistered writes or live-database copies.
After: print exactly one aggregate ``VERDICT`` and return a matching status;
the ``snapshot-start`` subcommand is the only part of this module that writes.
"""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import yaml


sys.dont_write_bytecode = True

# close_pipeline.py invokes this guard as a bare script (sys.executable,
# this file's path), never as `python -m`, and only sets ``cwd`` -- cwd does
# not add anything to sys.path. Without this, `from scripts.flight import
# measure_retention_inventory` only resolved by accident, when the caller's
# own shell happened to carry this repo on PYTHONPATH (CO-256, measured: run
# from another cwd with no PYTHONPATH -> ModuleNotFoundError).
_MOTOR_ROOT = Path(__file__).resolve().parents[2]
if str(_MOTOR_ROOT) not in sys.path:
    sys.path.insert(0, str(_MOTOR_ROOT))

REQUIRED = ("ruta_o_patron", "script_linea", "dueno", "clase")
CLASSES = {"fundamental", "rotacion", "efimero"}
TIPOS_PRODUCTOR = {"script", "sesion"}
_CITATION = re.compile(r"^(?P<path>.+):(?P<line>[1-9][0-9]*)$")
_LIVE_DB = re.compile(r"(?:statev2\.sqlite|kilo\.db|opencode\.db)", re.I)
_COPY = re.compile(r"(?:shutil\.(?:copy|copyfile|copy2|copytree)|copyfile\s*\()", re.I)
_WRITE = re.compile(
    r"(?:\.write_text\s*\(|\.write_bytes\s*\(|open\s*\([^\n]*['\"](?:w|a|x)|"
    r"json\.dump\s*\(|\.mkdir\s*\()"
)
START_PHOTO_NAME = "l1_start_photo.json"


def load_registry(path: Path) -> dict[str, Any]:
    """Load YAML without mutating its source tree."""
    try:
        value = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ValueError(f"registro ilegible: {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise ValueError("registro debe ser un objeto YAML")
    return value


def validate_registry(registry: dict[str, Any]) -> list[str]:  # noqa: C901
    """Return schema findings; an empty list means the schema is valid."""
    entries = registry.get("productores")
    if not isinstance(entries, list):
        return ["productores debe ser una lista"]
    findings: list[str] = []
    for index, entry in enumerate(entries):
        label = f"productores[{index}]"
        if not isinstance(entry, dict):
            findings.append(f"{label}: debe ser un objeto")
            continue
        for field in REQUIRED:
            if not entry.get(field):
                findings.extend([f"{label}: falta {field}"])
        if entry.get("clase") not in CLASSES:
            findings.append(f"{label}: clase invalida")
        tipo = entry.get("tipo_productor", "script")
        if tipo not in TIPOS_PRODUCTOR:
            findings.append(f"{label}: tipo_productor invalido")
        has_rotation = isinstance(entry.get("rotacion"), dict)
        has_debt = isinstance(entry.get("ticket_deuda"), dict)
        if has_rotation == has_debt:
            findings.append(f"{label}: exige exactamente rotacion o ticket_deuda")
        if tipo == "sesion" and not has_debt:
            findings.append(f"{label}: tipo_productor sesion exige ticket_deuda")
        if has_rotation:
            rotation = entry["rotacion"]
            if not rotation.get("herramienta_linea") or not rotation.get("parametro"):
                findings.append(f"{label}: rotacion incompleta")
        if has_debt and not entry["ticket_deuda"].get("criterio_salida"):
            findings.append(f"{label}: ticket_deuda sin criterio_salida")
    return findings


def _citation(value: object) -> tuple[str, int] | None:
    if not isinstance(value, str):
        return None
    match = _CITATION.match(value.strip())
    if not match:
        return None
    return match.group("path"), int(match.group("line"))


def _resolve_one(
    root: Path, value: object, label: str, expected: object
) -> tuple[str | None, str | None]:
    """Resolve one citation and classify blocking findings separately.

    Before: ``value`` is a candidate ``path:line`` citation and ``expected``
    is the declared anchor for it (may be falsy).
    During: resolve the anchor across the whole file, allowing only a unique
    displacement to become a non-blocking warning; ambiguous displacement
    remains blocking.
    After: return ``(blocking, warning)``, with at most one non-None finding.
    """
    parsed = _citation(value)
    if parsed is None:
        return f"cita rota {label}: {value}", None
    relative, line_number = parsed
    path = (root / relative).resolve()
    try:
        if root.resolve() not in path.parents and path != root.resolve():
            return f"cita fuera del motor {label}: {value}", None
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError) as exc:
        return f"cita rota {label}: {value} ({type(exc).__name__})", None
    if not expected and (
        line_number > len(lines) or not lines[line_number - 1].strip()
    ):
        return f"cita rota {label}: {value}", None
    if not expected:
        return f"cita sin ancla {label}: {value}", None
    matches = [
        index for index, line in enumerate(lines, start=1) if str(expected) in line
    ]
    if not matches:
        return f"cita rota {label}: {value} (ancla ausente del fichero)", None
    if len(matches) == 1:
        if matches[0] == line_number:
            return None, None
        return (
            None,
            f"cita desactualizada (informativa, no bloqueante) {label}: "
            f"declarada en linea {line_number}, ancla real en linea {matches[0]}",
        )
    if line_number in matches:
        return None, None
    return (
        f"cita ambigua {label}: {value} (ancla '{expected}' aparece en "
        f"lineas {matches}; declara un ancla mas especifica)",
        None,
    )


def resolve_registry_citations(
    registry: dict[str, Any], motor_root: Path
) -> tuple[list[str], list[str]]:
    """Resolve all citations and return blocking findings plus warnings.

    Before: ``registry`` contains producer citations and ``motor_root`` is the
    root against which their paths must be resolved.
    During: resolve every script and rotation citation afresh, preserving
    blocking findings while collecting unique-anchor displacements as warnings.
    After: return ``(blocking, warnings)`` for the L1 guard to aggregate.
    """
    blocking: list[str] = []
    warnings: list[str] = []
    for index, entry in enumerate(registry.get("productores", [])):
        label = f"productores[{index}]"
        finding, warning = _resolve_one(
            motor_root,
            entry.get("script_linea"),
            f"{label}.script_linea",
            entry.get("script_contiene"),
        )
        if finding:
            blocking.append(finding)
        if warning:
            warnings.append(warning)
        rotation = entry.get("rotacion")
        if isinstance(rotation, dict):
            finding, warning = _resolve_one(
                motor_root,
                rotation.get("herramienta_linea"),
                f"{label}.rotacion",
                rotation.get("herramienta_contiene"),
            )
            if finding:
                blocking.append(finding)
            if warning:
                warnings.append(warning)
    return blocking, warnings


def _entry_covers_script(entry: dict[str, Any], relative: str) -> bool:
    citation = _citation(entry.get("script_linea"))
    return citation is not None and citation[0].replace("\\", "/") == relative.replace(
        "\\", "/"
    )


def detect_live_database_copies(paths: list[Path]) -> list[str]:
    """Find direct copies of the three forbidden live databases."""
    findings: list[str] = []
    for path in paths:
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            continue
        if _COPY.search(text) and _LIVE_DB.search(text):
            findings.append(f"copia de base viva: {path}")
    return findings


def _new_script_paths(motor_root: Path, base: str) -> list[Path]:
    """Collect scripts ADDED in ``base..HEAD`` (plus untracked), never modified ones.

    Before: ``base`` names a commit that predates the pipeline's own local
    commits (never the pipeline's own tip).
    During: ``--diff-filter=A`` only, so a pre-existing script edited inside
    the range is never mistaken for a brand-new, unregistered producer.
    After: return the sorted, de-duplicated set of real added/untracked files.
    """
    paths: set[Path] = set()
    commands = [
        ["git", "diff", "--name-only", "--diff-filter=A", base, "--", "scripts"],
        ["git", "ls-files", "--others", "--exclude-standard", "--", "scripts"],
    ]
    for command in commands:
        try:
            result = subprocess.run(  # noqa: S603
                command, cwd=motor_root, capture_output=True, text=True, check=False
            )
        except OSError:
            continue
        if result.returncode == 0:
            paths.update(
                motor_root / line.strip()
                for line in result.stdout.splitlines()
                if line.strip().endswith(".py")
            )
    return sorted(path for path in paths if path.is_file())


def detect_new_producers(
    motor_root: Path,
    base: str,
    registry: dict[str, Any],
    exclude: set[Path | str] | None = None,
) -> list[str]:
    """Find new scripts that write but have no producer citation."""
    excluded = {str(item) for item in (exclude or set())}
    findings: list[str] = []
    for path in _new_script_paths(motor_root, base):
        if str(path) in excluded or path.name == "check_producer_registry.py":
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            continue
        if _WRITE.search(text):
            relative = path.relative_to(motor_root).as_posix()
            if not any(
                _entry_covers_script(entry, relative)
                for entry in registry.get("productores", [])
            ):
                findings.append(f"productor nuevo sin registro: {relative}")
    return findings


def compare_inventory_photos(
    before: dict[str, Any], after: dict[str, Any], registered_families: set[str]
) -> list[str]:
    """Return non-blocking findings for family growth not represented in registry."""
    findings: list[str] = []
    for label in set(before.get("roots", {})) | set(after.get("roots", {})):
        left = before.get("roots", {}).get(label, {}).get("families", {})
        right = after.get("roots", {}).get(label, {}).get("families", {})
        for family in set(right) - set(left):
            if family not in registered_families:
                findings.extend([f"crecimiento sin productor: {label}/{family}"])
    return findings


def aggregate_verdict(blocking: list[str]) -> tuple[str, int]:
    """Map blocking findings to the close-pipeline verdict contract.

    ``blocking`` already carries only blocking-category findings -- the
    caller is responsible for keeping warnings in their own list. This
    function never re-derives category by sniffing the finding's own text
    (a path or a debt note that happens to contain a word like "warning" or
    "crecimiento" must still block, H5).
    """
    return ("FAIL", 1) if blocking else ("GREEN", 0)


def _rev_parse(root: Path, ref: str) -> str | None:
    """Resolve one git ref to a full SHA, or None without raising."""
    try:
        result = subprocess.run(  # noqa: S603
            ["git", "rev-parse", "--verify", ref],  # noqa: S607
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    if result.returncode != 0:
        return None
    value = result.stdout.strip()
    return value or None


def _merge_base(root: Path, a: str, b: str) -> str | None:
    """Resolve the merge-base of two refs, or None without raising."""
    try:
        result = subprocess.run(  # noqa: S603
            ["git", "merge-base", a, b],  # noqa: S607
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    if result.returncode != 0:
        return None
    value = result.stdout.strip()
    return value or None


def _resolve_base(project_root: Path, motor_root: Path, pipeline: str) -> str | None:
    """Resolve the pre-flight baseline, never the pipeline's own HEAD (H1).

    Before: the pipeline state (when it exists) carries ``remote_sha_by_repo``
    captured before this flight's local, unpushed commits.
    During: merge-base that remote sha with the current motor HEAD, so the
    range covers exactly the commits this flight added locally.
    After: return the resolved base sha, or None when it cannot be
    determined -- the caller must fail closed to NO_VERIFICABLE, never fall
    back to HEAD.
    """
    state_path = (
        project_root / ".agent" / "runtime" / "pipeline_close" / pipeline / "state.json"
    )
    remote_sha = None
    try:
        if state_path.is_file():
            state = yaml.safe_load(state_path.read_text(encoding="utf-8")) or {}
            remote_sha = state.get("remote_sha_by_repo", {}).get("motor") or None
    except (OSError, yaml.YAMLError):
        remote_sha = None
    if not remote_sha:
        return None
    head = _rev_parse(motor_root, "HEAD")
    if not head:
        return None
    return _merge_base(motor_root, remote_sha, head)


def _registered_families(inventory: Any, registry: dict[str, Any]) -> set[str]:
    """Before: ``inventory`` is the caller's already-imported scanner module.
    During: never import here -- a second deferred import of the same
    module in a function with no ``except ImportError`` handler is exactly
    what the cold-script-imports guard rejects.
    After: return the set of family keys the registry already covers.
    """
    return {
        inventory.family_key(Path(str(item.get("ruta_o_patron", ""))).name)
        for item in registry.get("productores", [])
    }


def _start_photo_path(project_root: Path, pipeline: str) -> Path:
    return (
        project_root
        / ".agent"
        / "runtime"
        / "pipeline_close"
        / pipeline
        / START_PHOTO_NAME
    )


def _inventory_findings(
    project_root: Path, motor_root: Path, pipeline: str, registry: dict[str, Any]
) -> list[str]:
    """Compare the start photo (if any) against a fresh scan now (m-12, H4).

    Before: the start photo, when present, was captured by the separate
    ``snapshot-start`` subcommand before this flight's local commits grew.
    During: this function never writes -- L1 stays read-only (m-14) -- it
    only reads the existing photo and takes one in-memory scan of the same
    labelled roots.
    After: return WARN-only findings; an absent start photo is its own named
    WARN, never silence.
    """
    try:
        from scripts.flight import measure_retention_inventory as inventory
    except ImportError:
        return ["inventario no verificable"]
    photo_path = _start_photo_path(project_root, pipeline)
    if not photo_path.is_file():
        return ["foto de arranque ausente (crecimiento no medido)"]
    try:
        before = inventory._load_photo(photo_path)
    except (inventory.UsageError, OSError):
        return ["foto de arranque ilegible (crecimiento no medido)"]
    now = time.time()
    after = {
        "roots": {
            "project": inventory._scan_root(project_root.resolve(), 1.0, now),
            "motor": inventory._scan_root(motor_root.resolve(), 1.0, now),
        }
    }
    registered = _registered_families(inventory, registry) | {
        "(oculto)",
        "(sin-letras)",
    }
    return compare_inventory_photos(before, after, registered)


def run_guard(
    project_root: Path, motor_root: Path, pipeline: str
) -> tuple[str, int, list[str], list[str]]:
    """Run all L1 checks without creating an inventory artifact or other file.

    Before: ``project_root``, ``motor_root`` and ``pipeline`` identify the
    read-only close-pipeline check and its registry.
    During: aggregate schema and blocking citation findings, while preserving
    citation warnings separately from the other inventory warnings.
    After: return ``(verdict, rc, blocking, warnings)`` without writing files.
    """
    registry_path = motor_root / ".agent" / "config" / "producer_registry.yaml"
    blocking: list[str] = []
    warnings: list[str] = []
    try:
        registry = load_registry(registry_path)
    except ValueError as exc:
        return "FAIL", 1, [str(exc)], []
    blocking.extend(validate_registry(registry))
    registry_blocking, registry_warnings = resolve_registry_citations(
        registry, motor_root
    )
    blocking.extend(registry_blocking)
    warnings.extend(registry_warnings)
    base = _resolve_base(project_root, motor_root, pipeline)
    if base is None:
        return (
            "NO_VERIFICABLE",
            2,
            [
                "base del corte no determinable (remote_sha_by_repo.motor o HEAD "
                "ausente, o merge-base no resuelve)"
            ],
            [],
        )
    scripts = _new_script_paths(motor_root, base)
    blocking.extend(detect_live_database_copies(scripts))
    blocking.extend(
        detect_new_producers(
            motor_root,
            base,
            registry,
            exclude={motor_root / "scripts" / "flight" / "check_producer_registry.py"},
        )
    )
    warnings.extend(_inventory_findings(project_root, motor_root, pipeline, registry))
    try:
        if shutil.disk_usage(project_root).free < 100 * 1024**3:
            warnings.append("disco libre bajo 100 GB")
    except OSError:
        warnings.append("disco libre no verificable")
    verdict, rc = aggregate_verdict(blocking)
    return verdict, rc, blocking, warnings


def _cmd_check(args: argparse.Namespace) -> int:
    """Run the read-only L1 verdict and print it (default, unchanged CLI)."""
    try:
        verdict, rc, blocking, warnings = run_guard(
            args.project_root, args.motor_root, args.pipeline
        )
    except (OSError, ValueError, TypeError) as exc:
        verdict, rc, blocking, warnings = "NO_VERIFICABLE", 2, [str(exc)], []
    for finding in blocking:
        print(f"STEP blocking: {finding}")
    for warning in warnings:
        print(f"STEP warning: {warning}")
    print(f"VERDICT: {verdict}")
    return rc


def _cmd_snapshot_start(args: argparse.Namespace) -> int:
    """Capture the pipeline-start inventory photo (H4, separate from L1 itself).

    Before: the pipeline has not yet grown locally; this is NOT invoked by
    the L1 phase, which stays read-only.
    During: reuse ``measure_retention_inventory``'s own scan/commit/write
    primitives directly (never its ``_snapshot`` CLI wrapper, whose
    ``--out``-outside-every-root rule would reject writing under
    ``<project_root>/.agent/runtime/pipeline_close/`` while also scanning
    ``project_root`` itself) and assemble the same schema-versioned photo
    shape by hand, labelling the project and motor roots so L1 can later
    diff by label.
    After: the photo exists exclusively once; a repeat call for the same
    pipeline fails loudly instead of silently overwriting evidence.
    """
    import datetime as dt

    try:
        from scripts.flight import measure_retention_inventory as inventory
    except ImportError as exc:
        print(f"STEP blocking: foto de arranque no escrita: {exc}")
        print("VERDICT: FAIL")
        return 1

    out = _start_photo_path(args.project_root, args.pipeline)
    now = time.time()
    records = {
        "project": inventory._scan_root(args.project_root.resolve(), 60.0, now),
        "motor": inventory._scan_root(args.motor_root.resolve(), 60.0, now),
    }
    motor_sha, motor_reason = inventory._commit(args.motor_root)
    commits: dict[str, Any] = {
        "motor": motor_sha if motor_sha else {"sha": None, "reason": motor_reason}
    }
    measured = sum(not record["absent"] for record in records.values())
    partial = any(record["partial"] for record in records.values())
    stamp = dt.datetime.fromtimestamp(now, dt.timezone.utc).isoformat(
        timespec="seconds"
    )
    if stamp.endswith("+00:00"):
        stamp = stamp[:-6] + "Z"
    photo = {
        "schema_version": inventory.SCHEMA_VERSION,
        "captured_at": stamp,
        "flight_id": args.pipeline,
        "commits": commits,
        "denominator": {"requested": len(records), "measured": measured},
        "partial": partial,
        "roots": records,
        "reasons": [
            f"{label}: {reason}"
            for label, record in records.items()
            for reason in record["reasons"]
        ],
    }
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        inventory._write_exclusive(out, photo)
    except OSError as exc:
        print(f"STEP blocking: foto de arranque no escrita: {exc}")
        print("VERDICT: FAIL")
        return 1
    print(
        f"STEP warning: foto de arranque {('parcial' if partial else 'completa')}: {out}"
    )
    print("VERDICT: GREEN")
    return 0


def main(argv: list[str] | None = None) -> int:
    """Parse the close-pipeline CLI and emit one exact aggregate verdict.

    ``command`` defaults to ``check`` so the existing close-pipeline call
    site (``--project-root --motor-root --pipeline`` with no positional)
    keeps behaving exactly as before.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command", nargs="?", default="check", choices=("check", "snapshot-start")
    )
    parser.add_argument("--project-root", type=Path, required=True)
    parser.add_argument("--motor-root", type=Path, required=True)
    parser.add_argument("--pipeline", required=True)
    args = parser.parse_args(argv)
    if args.command == "snapshot-start":
        return _cmd_snapshot_start(args)
    return _cmd_check(args)


if __name__ == "__main__":
    raise SystemExit(main())
