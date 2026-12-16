#!/usr/bin/env python3
"""Integrated motor<->destino integration gate (WOT-2026-008f).

A single wrapper that validates the motor/destino gearing and operational
lifecycle by DELEGATING to live checks instead of reinventing validators:

- ``motor_destination_link.json`` resolves coherent motor_root + destination_root
  (fail-closed on missing/invalid link).
- destination authority is canonical for the destination tree (reuses
  authority_report helpers by import; does NOT call its motor-only main()).
- destination context resolves the motor link (reuses destination_context).
- operational pre-push gate (delegates to check_destino_publish_ready.main()).
- OPTIONAL first-publication audit behind an explicit flag (delegates to
  classify_publication.build_manifest(), dry-run, never mutates the repo).

Exit codes:
  0: integration OK (operational gate green; audit clean if requested)
  1: an integration check failed (authority, publish-ready, or audit finding)
  2: pre-push gate reports a non-publishable but non-error state (STATUS gate)
  3: configuration error (link missing/invalid, project root missing)

The default mode is the everyday operational gate. The historical
first-publication scan is more expensive and only runs with
``--audit-publication`` so a pre-push gate is never mixed with a history scan.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path


# Bootstrap: motor root on sys.path so scripts.* delegation imports resolve.
_MOTOR_ROOT_BOOTSTRAP = Path(__file__).resolve().parent.parent
if str(_MOTOR_ROOT_BOOTSTRAP) not in sys.path:
    sys.path.insert(0, str(_MOTOR_ROOT_BOOTSTRAP))

from scripts.authority_report import (  # noqa: E402
    detect_legacy_copies,
    find_all_agent_dirs,
    is_canonical_authority,
)
from scripts.check_destino_publish_ready import main as publish_ready_main  # noqa: E402
from scripts.classify_publication import build_manifest  # noqa: E402
from scripts.destination_context import (  # noqa: E402
    compute_motor_drift,
    resolve_motor_link,
)
from scripts.mark_destination_adopted import (  # noqa: E402
    classify_destination_adoption,
)


# Exit codes (documented in the module docstring and --help).
EXIT_OK = 0
EXIT_CHECK_FAILED = 1
EXIT_STATUS_NOT_PUBLISHABLE = 2
EXIT_CONFIG_ERROR = 3


def check_destination_authority(project_root: Path) -> tuple[bool, str]:
    """Confirm <project_root>/.agent/collaboration is the canonical authority.

    Reuses authority_report helpers BY IMPORT (is_canonical_authority,
    find_all_agent_dirs, detect_legacy_copies). This deliberately does NOT use
    authority_report.main(), which is CLI-only and hardcodes the motor as the
    canonical root; here the canonical root is the destination's own collab dir.

    Before: project_root points at a repo_destino.
    During: treats <project_root>/.agent/collaboration as canonical and scans the
            destination tree for divergent live copies (split-brain).
    After: returns (ok, diagnostic); no mutation.
    """
    canonical_root = project_root / ".agent" / "collaboration"
    if not canonical_root.exists():
        return False, (
            f"[AUTHORITY] canonical .agent/collaboration not found at {canonical_root}"
        )
    copies = find_all_agent_dirs(project_root)
    if not any(is_canonical_authority(p, canonical_root) for p in copies):
        return False, (
            f"[AUTHORITY] {canonical_root} exists but is not an active authority "
            "(no work_plan.md)."
        )
    legacy = detect_legacy_copies(copies, str(canonical_root))
    # Backup snapshots (.agent/backups/, _backups/) are intentional historical
    # copies, not an operational split-brain. detect_legacy_copies only filters
    # test fixtures, so exclude backups here (the guarded authority_report.py
    # is not modified). Any remaining copy is a real divergence.
    operational_legacy = {
        path: ticket
        for path, ticket in legacy.items()
        if "backup" not in path.lower().replace("\\", "/")
    }
    if operational_legacy:
        listed = ", ".join(sorted(operational_legacy))
        return False, f"[AUTHORITY] split-brain: legacy collaboration copies: {listed}"
    return True, f"[AUTHORITY] single canonical authority: {canonical_root}"


def check_link(project_root: Path, motor_root_arg: Path | None) -> tuple[bool, str]:
    """Validate motor_destination_link.json resolves coherent roots.

    resolve_motor_link() only guarantees the 'motor_root' key, so this also
    validates 'destination_root' (it must exist and match --project-root) and,
    when provided, that --motor-root agrees with the link. Fails closed on a
    missing or invalid link.
    """
    link = resolve_motor_link(project_root)
    if link is None:
        return False, (
            "[LINK] motor_destination_link.json missing or invalid at "
            f"{project_root / '.agent' / 'config' / 'motor_destination_link.json'}"
        )
    motor_root = link.get("motor_root")
    destination_root = link.get("destination_root")
    if not motor_root:
        return False, "[LINK] link has no 'motor_root'."
    if not destination_root:
        return False, "[LINK] link has no 'destination_root'."
    try:
        if Path(destination_root).resolve() != project_root.resolve():
            return False, (
                f"[LINK] destination_root {destination_root} does not match "
                f"--project-root {project_root}"
            )
        if motor_root_arg is not None and (
            Path(motor_root).resolve() != motor_root_arg.resolve()
        ):
            return False, (
                f"[LINK] link motor_root {motor_root} does not match "
                f"--motor-root {motor_root_arg}"
            )
        # The resolved motor_root must exist on disk. Validating it here keeps a
        # missing motor_root as a config error (exit 3) instead of letting it
        # degrade into the pre-push gate's generic failure (which we map to 1).
        effective_motor = motor_root_arg if motor_root_arg is not None else motor_root
        if not Path(effective_motor).exists():
            return False, f"[LINK] motor_root does not exist on disk: {effective_motor}"
    except (OSError, ValueError) as exc:
        return False, f"[LINK] could not resolve link roots: {exc}"
    return True, f"[LINK] motor_root + destination_root coherent ({motor_root})"


def check_destination_context(project_root: Path) -> tuple[bool, str]:
    """Confirm the destination context resolves the motor link (no mutation)."""
    link = resolve_motor_link(project_root)
    if link is None or not link.get("motor_root"):
        return False, "[CONTEXT] destination context cannot resolve motor link."
    return True, "[CONTEXT] destination context resolves motor link."


# Manifest verdicts that mean the repo is publishable. Anything else (secrets,
# NO_ACEPTAR_TODAVIA, DECIDE_PENDING, ...) is a blocking audit finding, even when
# no secret was found (e.g. MOTOR_ROOT_PUBLICATION_GUARD).
_PUBLISHABLE_VERDICTS = frozenset({"LISTO_PARA_PUBLICAR", "LISTO_CON_REDACTIONS"})


def run_publication_audit(motor_root: Path) -> tuple[bool, str]:
    """Optional first-publication audit. Delegates to build_manifest (dry-run).

    Only runs behind --audit-publication. Never mutates the repo. Evaluates the
    manifest's own verdict/blocked_reasons (not just secret findings): the
    manifest can be non-publishable without secrets (e.g. motor-root guard,
    dirty tree, pending decisions). The audit passes only when the verdict is
    publishable.
    """
    manifest = build_manifest(motor_root, scan_history=True, out_path=None)
    verdict = manifest.get("verdict")
    if verdict in _PUBLISHABLE_VERDICTS:
        return True, f"[AUDIT] publication audit clean (verdict={verdict})."
    reasons = manifest.get("blocked_reasons") or []
    codes = ", ".join(r.get("code", "?") for r in reasons) or "none"
    tree = manifest.get("tree_secret_scan", {}).get("findings") or []
    history = manifest.get("history_secret_scan", {}).get("findings") or []
    return False, (
        f"[AUDIT] publication NOT acceptable: verdict={verdict}; "
        f"blocked_reasons=[{codes}]; "
        f"secrets(tree={len(tree)}, history={len(history)})."
    )


def check_destination_adoption(
    project_root: Path, motor_root_arg: Path | None
) -> tuple[bool, str]:
    """Require the destination to be adopted, current, and prefix-coherent.

    Before: ``check_link`` has already accepted the destination link.
    During: Injects the read-only drift signal into the shared classifier and
            converts every unexpected classifier error to a failed check.
    After: Returns false only for ``INDETERMINADO``; legacy and drift-warning
           states preserve the pre-existing integration behavior.
    """
    link = resolve_motor_link(project_root)
    try:
        effective_motor_root = motor_root_arg or Path(str(link["motor_root"]))
        state = classify_destination_adoption(
            project_root,
            effective_motor_root,
            drift_warning=compute_motor_drift(link),
        )
    except Exception:
        state = "INDETERMINADO"
    # NO_INSTALADO y LEGACY_SIN_ADOPTAR: comportamiento previo del guard, no bloquean.
    # ADOPTADO_AL_DIA y ADOPTADO_DESFASADO (drift): OK, drift es WARN nunca gate.
    # Solo INDETERMINADO bloquea (adopted=true + evidencia contradictoria, dado el
    # reordenamiento de precedencia ya aplicado en classify_destination_adoption).
    return state != "INDETERMINADO", state


def _adoption_gate_allows_integration(
    project_root: Path, motor_root_arg: Path | None
) -> bool:
    """Apply the CO-287 adoption policy without changing legacy gate results.

    Before: the link/root check has already passed.
    During: Allows legacy, current, and drift-warning states; blocks only an
            indeterminate state whose link explicitly declares adoption.
    After: Returns false only for the newly blocking contradictory case.
    """
    _adoption_ok, adoption_state = check_destination_adoption(
        project_root, motor_root_arg
    )
    print(f"[ADOPTION] DESTINO_ESTADO={adoption_state}")
    if adoption_state in {"ADOPTADO_AL_DIA", "ADOPTADO_DESFASADO"}:
        return True
    link = resolve_motor_link(project_root)
    if adoption_state == "INDETERMINADO" and link and link.get("adopted") is True:
        print("[ADOPTION] adopted link has contradictory evidence")
        return False
    print(f"[ADOPTION] informational state: {adoption_state}")
    return True


def run_integration(
    project_root: Path,
    motor_root_arg: Path | None,
    audit_publication: bool,
) -> int:
    """Run the integration gate. Returns one of the EXIT_* codes."""
    # 1. Link first: everything else needs coherent roots.
    ok, diag = check_link(project_root, motor_root_arg)
    print(diag)
    if not ok:
        return EXIT_CONFIG_ERROR

    # 2. Adoption is a fail-closed prerequisite for integration.
    # Fase B handles an unadopted legacy destination before operating, so keep
    # the historical integration result for NO_INSTALADO/LEGACY. Drift is a
    # warning signal too. Only contradictory evidence on an explicitly adopted
    # link is a new blocking condition.
    if not _adoption_gate_allows_integration(project_root, motor_root_arg):
        return EXIT_CHECK_FAILED

    # 3. Destination authority (canonical, no split-brain).
    ok, diag = check_destination_authority(project_root)
    print(diag)
    if not ok:
        return EXIT_CHECK_FAILED

    # 4. Destination context resolves the motor link.
    ok, diag = check_destination_context(project_root)
    print(diag)
    if not ok:
        return EXIT_CHECK_FAILED

    # 5. Operational pre-push gate (delegate by import, propagate exit code).
    argv = ["--project-root", str(project_root)]
    if motor_root_arg is not None:
        argv += ["--motor-root", str(motor_root_arg)]
    print("[GATE] delegating to check_destino_publish_ready.main()")
    rc = publish_ready_main(argv)
    if rc == 1 or rc == 3:
        return EXIT_CHECK_FAILED
    if rc == 2:
        return EXIT_STATUS_NOT_PUBLISHABLE

    # 6. Optional first-publication audit (explicit flag only).
    if audit_publication:
        ok, diag = run_publication_audit(project_root)
        print(diag)
        if not ok:
            return EXIT_CHECK_FAILED

    print("[OK] motor<->destino integration gate passed.")
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Integrated motor<->destino integration + lifecycle gate.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Exit codes: 0 OK; 1 check failed; 2 STATUS not publishable; "
            "3 config error (link/root)."
        ),
    )
    parser.add_argument(
        "--project-root",
        required=True,
        type=Path,
        help="Ruta al repo_destino (workspace activo).",
    )
    parser.add_argument(
        "--motor-root",
        default=None,
        type=Path,
        help="Ruta al repo_motor. Si se omite, se resuelve desde el link.",
    )
    parser.add_argument(
        "--audit-publication",
        action="store_true",
        help="Corre la auditoria de primera publicacion (dry-run, mas cara). "
        "Por defecto solo corre el gate operativo pre-push.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    project_root = args.project_root.resolve()
    if not project_root.exists():
        print(f"[ERROR] --project-root no existe: {project_root}", file=sys.stderr)
        return EXIT_CONFIG_ERROR
    return run_integration(project_root, args.motor_root, args.audit_publication)


if __name__ == "__main__":
    sys.exit(main())
