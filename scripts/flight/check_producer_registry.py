"""Read-only L1 guard for the producer registry.

Before: the motor, destination and pipeline identity are supplied by the
canonical close-pipeline caller.
During: validate the versioned registry, resolve every citation, reuse the
read-only inventory scanner, and inspect newly added scripts for unregistered
writes or live-database copies.
After: print exactly one aggregate ``VERDICT`` and return a matching status.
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

REQUIRED = ("ruta_o_patron", "script_linea", "dueno", "clase")
CLASSES = {"fundamental", "rotacion", "efimero"}
_CITATION = re.compile(r"^(?P<path>.+):(?P<line>[1-9][0-9]*)$")
_LIVE_DB = re.compile(r"(?:statev2\.sqlite|kilo\.db|opencode\.db)", re.I)
_COPY = re.compile(r"(?:shutil\.(?:copy|copyfile|copy2|copytree)|copyfile\s*\()", re.I)
_WRITE = re.compile(
    r"(?:\.write_text\s*\(|\.write_bytes\s*\(|open\s*\([^\n]*['\"](?:w|a|x)|"
    r"json\.dump\s*\(|\.mkdir\s*\()"
)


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
        has_rotation = isinstance(entry.get("rotacion"), dict)
        has_debt = isinstance(entry.get("ticket_deuda"), dict)
        if has_rotation == has_debt:
            findings.append(f"{label}: exige exactamente rotacion o ticket_deuda")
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
    root: Path, value: object, label: str, expected: object = None
) -> str | None:
    parsed = _citation(value)
    if parsed is None:
        return f"cita rota {label}: {value}"
    relative, line_number = parsed
    path = (root / relative).resolve()
    try:
        if root.resolve() not in path.parents and path != root.resolve():
            return f"cita fuera del motor {label}: {value}"
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError) as exc:
        return f"cita rota {label}: {value} ({type(exc).__name__})"
    if line_number > len(lines) or not lines[line_number - 1].strip():
        return f"cita rota {label}: {value}"
    if expected and str(expected) not in lines[line_number - 1]:
        return f"cita desplazada {label}: {value}"
    return None


def resolve_registry_citations(registry: dict[str, Any], motor_root: Path) -> list[str]:
    """Resolve all citations afresh on every call, with optional text anchors."""
    findings: list[str] = []
    for index, entry in enumerate(registry.get("productores", [])):
        label = f"productores[{index}]"
        finding = _resolve_one(
            motor_root,
            entry.get("script_linea"),
            f"{label}.script_linea",
            entry.get("script_contiene"),
        )
        if finding:
            findings.append(finding)
        rotation = entry.get("rotacion")
        if isinstance(rotation, dict):
            finding = _resolve_one(
                motor_root, rotation.get("herramienta_linea"), f"{label}.rotacion"
            )
            if finding:
                findings.append(finding)
    return findings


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
    """Collect added or untracked scripts relative to the pipeline baseline."""
    paths: set[Path] = set()
    commands = [
        ["git", "diff", "--name-only", "--diff-filter=ACMR", base, "--", "scripts"],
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
    """Map blocking findings to the close-pipeline verdict contract."""
    actual_blocking = [
        item
        for item in blocking
        if not any(
            marker in item.lower()
            for marker in ("warning", "crecimiento", "disco libre")
        )
    ]
    return ("FAIL", 1) if actual_blocking else ("GREEN", 0)


def _inventory_warning(project_root: Path, registry: dict[str, Any]) -> str | None:
    try:
        from scripts.flight import measure_retention_inventory as inventory

        record = inventory._scan_root(project_root.resolve(), 1.0, time.time())
    except (OSError, ImportError, AttributeError):
        return "inventario no verificable"
    families = set(record.get("families", {}))
    registered = {
        inventory.family_key(Path(str(item.get("ruta_o_patron", ""))).name)
        for item in registry.get("productores", [])
    }
    unknown = sorted(families - registered - {"(oculto)", "(sin-letras)"})
    return f"crecimiento sin productor: {','.join(unknown)}" if unknown else None


def run_guard(
    project_root: Path, motor_root: Path, pipeline: str
) -> tuple[str, int, list[str], list[str]]:
    """Run all L1 checks without creating an inventory artifact or other file."""
    registry_path = motor_root / ".agent" / "config" / "producer_registry.yaml"
    blocking: list[str] = []
    warnings: list[str] = []
    try:
        registry = load_registry(registry_path)
    except ValueError as exc:
        return "FAIL", 1, [str(exc)], []
    blocking.extend(validate_registry(registry))
    blocking.extend(resolve_registry_citations(registry, motor_root))
    state_path = (
        project_root / ".agent" / "runtime" / "pipeline_close" / pipeline / "state.json"
    )
    base = "HEAD"
    try:
        state = (
            yaml.safe_load(state_path.read_text(encoding="utf-8"))
            if state_path.is_file()
            else {}
        )
        base = str(state.get("sha_by_repo", {}).get("motor") or "HEAD")
    except (OSError, yaml.YAMLError):
        pass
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
    warning = _inventory_warning(project_root, registry)
    if warning:
        warnings.append(warning)
    try:
        if shutil.disk_usage(project_root).free < 100 * 1024**3:
            warnings.append("disco libre bajo 100 GB")
    except OSError:
        warnings.append("disco libre no verificable")
    verdict, rc = aggregate_verdict(blocking)
    return verdict, rc, blocking, warnings


def main(argv: list[str] | None = None) -> int:
    """Parse the close-pipeline CLI and emit one exact aggregate verdict."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", type=Path, required=True)
    parser.add_argument("--motor-root", type=Path, required=True)
    parser.add_argument("--pipeline", required=True)
    args = parser.parse_args(argv)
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


if __name__ == "__main__":
    raise SystemExit(main())
