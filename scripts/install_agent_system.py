#!/usr/bin/env python3
"""
Install or sync the Agent System from orquestador_de_agentes/ motor central.

ARCHITECTURE: Central motor + destination workspace.
- The motor (operational code) lives once in the source repo (orquestador_de_agentes).
- The destination workspace keeps only .agent/ state, memory, events, and config.
- The installer prepares (bootstraps) the destination to consume the external motor.
- The motor is NOT copied to the destination.

Usage:
    python orquestador_de_agentes/scripts/install_agent_system.py --install
    python orquestador_de_agentes/scripts/install_agent_system.py --sync
        → Sync + auto-remove residues (strict, default)

    python orquestador_de_agentes/scripts/install_agent_system.py --sync --dry-run
        → Preview changes without modifying

    python orquestador_de_agentes/scripts/install_agent_system.py --sync --prune
        → Sync + interactively choose which residues to remove
"""

from __future__ import annotations

import argparse
import filecmp
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path


# Paths
REPO_ROOT = Path(__file__).resolve().parent.parent.parent
TEMPLATE_ROOT = Path(__file__).resolve().parent.parent
TEMPLATE_AGENT = TEMPLATE_ROOT / ".agent"
PROJECT_AGENT = REPO_ROOT / ".agent"

# Directories to preserve in the project instance.
# LOCAL_DIRS: data belonging to the user, never synchronized from the motor.
# "audits" holds periodic system-health audits the destination conserves
# (the motor executes them); they are destination-owned and never synced/pruned.
LOCAL_DIRS = {"collaboration", "runtime", "audits"}

# Paths deposited once by the installer; afterwards they belong to the destination.
# INSTALLER_MANAGED_PATHS: deposited once, then owned by destination.
# --sync will NOT prune or overwrite them, except a glossary.md that is still, byte
# for byte, one the motor shipped and retired (RETIRED_GLOSSARY_SHA256).
# Contrast with LOCAL_DIRS (never synced at all).
INSTALLER_MANAGED_PATHS: frozenset[str] = frozenset({"glossary.md", "microagents"})

# WOT-2026-219g: sha256 (LF endings) of the glossaries the motor shipped and no longer
# ships. An identical copy holds nothing of its owner's, so --sync may replace it.
RETIRED_GLOSSARY_SHA256: frozenset[str] = frozenset(
    {"48e2b690233e0e92845dec3f7657df711501ab9fca6a59b1d9db1254e78065d2"}
)
VOCABULARY_RELPATH = ".agent/rules/common/vocabulario_canonico.md"

# WOT-2026-053f: rutas que el instalador ESCRIBE EN RUNTIME (no vienen del arbol
# del motor) y que por tanto el calculo de residuos ve como "esta en el destino y
# no en el origen" -> las clasifica como residuo -> las PODA.
#
# REPRODUCIDO EN PRODUCCION 2026-08-09 contra el destino real `Crear_Texto_LLM`:
# un `--sync --yes` escribio el link (`[INFO] Wrote motor-destination link`) y
# ACTO SEGUIDO lo borro (`[PRUNED] config/motor_destination_link.json`), saliendo
# con `[SUCCESS]` y rc=0. El destino quedo HUERFANO: ese link es la unica via por
# la que resuelve `motor_root` (el motor NO se copia al destino), y es UNTRACKED,
# asi que git no lo recupera -- hubo que reconstruirlo a mano.
#
# POR QUE UNA CATEGORIA NUEVA Y NO `INSTALLER_MANAGED_PATHS`: aquella significa
# "depositado una vez, LUEGO ES DEL DESTINO"; su contrato es no podar Y no
# sobrescribir. El link es lo contrario: debe reescribirse en CADA sync, porque
# es donde vive el pin `motor_sha` -- congelarlo derrotaria el motivo mismo de
# correr `--sync`. Un bucle adversarial de 8 lentes marco por unanimidad el fix
# "meterlo en INSTALLER_MANAGED_PATHS" como ROTO por esa razon.
#
# MATIZ MEDIDO (por que ademas no habria funcionado): el filtro compara
# `r.parts[0]`, que para `config/motor_destination_link.json` es `config` -- no la
# ruta completa. Meter la ruta entera en aquel set no habria eximido nada, y meter
# `"config"` habria eximido el directorio ENTERO, que es demasiado amplio. De ahi
# que este set se compare por ruta relativa COMPLETA (`as_posix()`), no por
# primer segmento.
INSTALLER_RUNTIME_WRITTEN_PATHS: frozenset[str] = frozenset(
    {"config/motor_destination_link.json"}
)

# WOT-2026-053h: fichero OPCIONAL donde el motor DECLARA cual es su workspace de
# dogfooding: una linea con el NOMBRE del directorio hermano, resuelto contra
# `parent(motor_root)`. Se habla del ROL, no del nombre de ninguna instalacion
# concreta -- escribir aqui el nombre real de un workspace haria que el motor
# nombrase una maquina y `check_distribution_agnostic` lo bloquearia (lo hizo,
# durante la implantacion de este mismo ticket).
#
# POR QUE UNA DECLARACION Y NO UNA HEURISTICA (medido 2026-08-09): un destino que
# quiere escalar al motor (`prompts/escalate_to_motor.md`) tiene que escribir su
# sobre en el buzon del WORKSPACE DEL MOTOR, y hasta hoy no tenia de donde sacar
# esa ruta -- el link tiene 8 campos y NINGUNO la nombra. En el primer uso real
# del contrato el sobre aterrizo en el buzon del PROPIO destino emisor: forma
# correcta, superficie equivocada, rc=0 y cero senal de error.
#
# DOS DISCRIMINANTES CANDIDATOS, AMBOS DESCARTADOS POR MEDICION:
#   - "el destino cuyo `motor_root` es este motor" (el criterio que ya usa
#     `check_claude_settings_portability`): NO discrimina aqui -- medido, los DOS
#     destinos de esta maquina (`Crear_Texto_LLM` y el workspace) dan True.
#   - "el destino cuyo `ticket_prefix` coincide con el del motor": SI discrimina
#     (WOT vs CTL), pero el motor no declara su prefijo en `.agent/config/`, solo
#     en la prosa de `AGENTS.md`. Un discriminante que exige parsear prosa es
#     fragil y seria heuristica nueva -- justo lo que el STOP de degeneracion
#     prohibe.
# De ahi una DECLARACION explicita: barata, sin adivinar, y ausente por defecto
# (un motor que no la declare simplemente no propaga el campo).
MOTOR_WORKSPACE_DECLARATION = ".agent/config/motor_workspace.txt"


def read_motor_workspace_root(motor_root: Path) -> Path | None:
    """Resolve the motor's own dogfooding workspace, or None if undeclared.

    Before: ``motor_root`` is the motor repo root; the declaration file may or
        may not exist and may hold junk or a stale name.
    During: reads ``MOTOR_WORKSPACE_DECLARATION`` (a single line: the workspace
        directory NAME, resolved against ``parent(motor_root)``). A NAME and not
        an absolute path on purpose -- an absolute path would pin this machine
        and `check_distribution_agnostic` would (rightly) reject it as
        non-portable. No network, no subprocess, never raises.
    After: returns the resolved existing directory, or None when the file is
        absent, empty, unreadable or points at something that is not a
        directory. Returning None is a NORMAL outcome, not an error: callers
        must degrade (omit the field) instead of guessing a path.
    """
    try:
        decl = motor_root / MOTOR_WORKSPACE_DECLARATION
        if not decl.is_file():
            return None
        # Primera linea NO vacia y NO comentario: el fichero se documenta a si
        # mismo, asi que saltarse los `#` es parte del contrato, no un extra.
        name = next(
            (
                ln.strip()
                for ln in decl.read_text(encoding="utf-8").splitlines()
                if ln.strip() and not ln.strip().startswith("#")
            ),
            "",
        )
        if not name:
            return None
        # Un NOMBRE, no una ruta: rechaza separadores para que nadie cuele aqui
        # una ruta absoluta de su maquina.
        if "/" in name or "\\" in name or name in {".", ".."}:
            return None
        candidate = (motor_root.parent / name).resolve()
        return candidate if candidate.is_dir() else None
    except (OSError, UnicodeDecodeError, IndexError):
        return None


# Directories whose CONTENT belongs to the destination once it exists (WOT-2026-024d).
# The destination's Contract Formation Pipeline produces its artifacts here, so the
# installer must NEVER overwrite and NEVER prune them.
#
# WOT-2026-024h / DEC-024H-001: the motor NO LONGER ships a seed here. It used to
# version .agent/planning/ticket_contracts.md (49881 B) with 3 REAL dogfooding
# contracts (021k/023r/023s) that a fresh --install deposited into every new
# destination (measured 2026-07-21: 3 '## WOT-' headers in a clean tmp dest). That
# file is now out of version control; a fresh install deposits NOTHING here (probed:
# with no seed present, copy_tree does not even create planning/). The destination
# bootstraps its own planning by copying docs/contract_formation/templates/
# (docs/contract_formation/README.md:26).
#
# .agent/planning/ STAYS in MANIFEST.workspace on purpose: that entry is what makes
# the prune filter below protect the DESTINATION's own artifacts. Removing it would
# regress 024d, not complete 024h.
#
# Contrast with the two neighbouring mechanisms:
#   LOCAL_DIRS              -> never copied at all; a fresh install gets nothing.
#   INSTALLER_MANAGED_PATHS -> excluded from the residue/prune calculation only.
#   DESTINATION_OWNED_DIRS  -> never deposited, never clobbered, never pruned.
#
# The no-clobber half is now latent for planning (the motor ships nothing to clobber
# WITH) but stays load-bearing for any future destination-owned dir; the prune filter
# is what does the work today: --sync would otherwise DELETE every Contract Formation
# artifact the motor does not ship (repo_charter/plan_graph/decisions/evidence_catalog
# -- and now ticket_contracts.md too -- all look like residues).
DESTINATION_OWNED_DIRS: frozenset[str] = frozenset({"planning"})

# Generated / transient directories that should not be part of canonical sync.
IGNORED_NAMES = {"__pycache__", ".ruff_cache", ".tmp"}

# Paths deposited by copy_destination_bootstrap(); survive residue detection
# during sync. These use full path matching (not just r.parts[0] like
# INSTALLER_MANAGED_PATHS) to avoid over-broad exclusion.
INSTALLER_BOOTSTRAP_PATHS: frozenset[str] = frozenset(
    {
        "config/destination_context.json",
        # Generated by destination_context.py --bootstrap (destination_bootstrap.md
        # step 4 reads it). Pruning it on sync breaks the destination bootstrap
        # contract: the next session would find no map.
        "context/destination_map.md",
    }
)

# WOT-2026-140a: politica explicita POR RUTA para la configuracion del destino.
# Medido 2026-10-31 sobre destinos sinteticos aislados: `--sync` pisaba
# `config/agents.json` y `config/hooks_config.json` en TODOS los estados git
# (versionado, ignorado, sin versionar, sin .git) y podaba `context/project-map.json`,
# `config/destination_profile.json`, `config/agents.local.json` y
# `config/hooks_config.local.json` cuando no estaban versionados; si el motor tenia
# un `project-map.json` propio, lo copiaba ENCIMA del del destino. El dry-run solo
# contaba los ficheros copiados, no los nombraba.
#
# Tres politicas de COPIA (rutas relativas a `.agent/`):
#   NOCLOBBER  -> se deposita solo si el destino no lo tiene (patron de
#                 `destination_context.json` y `PROJECT.md`); la deriva respecto al
#                 motor se AVISA, nunca se fusiona.
#   ONLY       -> proyeccion o fichero propio del destino: el instalador NUNCA lo
#                 copia, ni en `--install` ni en `--sync`, aunque el motor lo tenga.
#   BACKUP     -> sigue siendo del motor (se actualiza) pero el original se guarda
#                 antes de pisarlo.
# Y una regla de CLASE para la PODA: ningun residuo bajo `config/` ni `context/` se
# poda (las exactas serian whack-a-mole: aparecieron `*.local.json` y los `.bak` de
# `agents_config.py --migrate`). `INSTALLER_BOOTSTRAP_PATHS` y
# `INSTALLER_RUNTIME_WRITTEN_PATHS` siguen vigentes (siguen exentos en silencio).
DESTINATION_NOCLOBBER_FILES: frozenset[str] = frozenset({"config/agents.json"})
DESTINATION_ONLY_FILES: frozenset[str] = frozenset(
    {
        "context/project-map.json",
        "config/destination_profile.json",
        "config/agents.local.json",
        "config/hooks_config.local.json",
    }
)
BACKUP_ON_UPDATE_FILES: frozenset[str] = frozenset({"config/hooks_config.json"})
PRUNE_PROTECTED_DIRS: tuple[str, ...] = ("config", "context")

# Backups de lo que el sync reemplaza. Viven bajo `runtime/` (LOCAL_DIRS: el sync no
# lo copia ni lo poda; el instalador lo mantiene en .gitignore del destino).
SYNC_BACKUP_REL = Path("runtime") / "sync_backups"
SYNC_BACKUP_KEEP = 10
_BACKUP_STAMP_RE = re.compile(r"^(\d{8}T\d{6}Z)(?:-(\d+))?$")
_REPARSE_POINT_ATTR = 0x400  # FILE_ATTRIBUTE_REPARSE_POINT: symlink Y junction (NTFS)
# Marcador fijo en el plan: la hora real solo existe al ejecutar, y el dry-run y el
# real deben imprimir el MISMO bloque `[PLAN]`.
PLAN_BACKUP_PLACEHOLDER = "runtime/sync_backups/<ts>"

# Claves que no cuentan como divergencia de `agents.json`: `active_profile` lo voltea
# el propio instalador a `host-project`; las otras dos son metadatos de migracion.
_AGENTS_DIVERGENCE_IGNORED_KEYS = frozenset({"active_profile", "_migrations", "_note"})
_PLAN_NAME_CAP = 8

VERSION_MANIFEST_NAME = ".version_manifest.json"
HOOKS_CONFIG_REL = Path("config") / "hooks_config.json"

# Host setup hook candidates (detected post-copy in destination)
HOST_SETUP_CANDIDATES = ("host-setup.sh", "host-setup.ps1")

# Manifest file for portable workspace allowlist
MANIFEST_WORKSPACE = "MANIFEST.workspace"
MANIFEST_WORKSPACE_VERSION = "1.0"

# WOT-2026-016p (N7 / B-PROJ): regenerable motor projections carry absolute
# local paths at runtime; if a destination versions them, every motor run
# re-contaminates the repo (bit in production 2026-07-03: redacted history got
# re-polluted between a filter-repo and a `git add -A`). install/sync therefore
# ensures these entries exist in the destination .gitignore.
PROJECTIONS_GITIGNORE_MARKER = (
    "# motor-managed: regenerable projections (WOT-2026-016p)"
)
PROJECTIONS_GITIGNORE_ENTRIES: tuple[str, ...] = (
    ".agent/context/project-map.json",
    ".agent/context/destination_map.md",
    ".agent/config/motor_destination_link.json",
    ".agent/.last_upgrade_result.json",
    ".agent/runtime/",
)
# WOT-2026-059f: the blanket .agent/collaboration/ was over-reaching -- only
# 6 specific files carry local C:\Users\<user>\ paths and leak PII on
# publication. STRATEGY_WOT-*.md and AUDIT_WOT-*.md are canonical artefacts
# and deliberately excluded (they version fine in a destination repo).
# The MOTOR itself versions .agent/collaboration/ for dogfooding, so these
# entries are added ONLY for destinations, i.e. when project_root != motor_root.
DESTINATION_ONLY_PROJECTION_ENTRIES: tuple[str, ...] = (
    ".agent/collaboration/work_plan.md",
    ".agent/collaboration/STATE.md",
    ".agent/collaboration/TURN.md",
    ".agent/collaboration/execution_log.md",
    ".agent/collaboration/notifications.md",
    ".agent/collaboration/review_queue.md",
)


# WOT-2026-059f: la memoria portable (archive/) es memoria CANONICA (AGENTS.md:
# "lo canonico es lo versionado"), pero el blanket .agent/runtime/ de arriba la
# oculta. Reabre SOLO ese subarbol con la cadena de niveles que git exige
# (no basta negar el fichero: el PADRE sigue excluido). El buffer
# observations.jsonl (posible PII, L1 sin promocionar) y el resto de
# .agent/runtime/ (scorecard, sesiones, etc.) siguen ocultos. Lineas
# SEPARADAS de PROJECTIONS_GITIGNORE_ENTRIES a proposito: esa tupla
# tambien se usa como PATHSPECS de `git ls-files` en
# `_tracked_managed_projections`, y un prefijo `!` ahi no es pathspec
# valido.
MEMORY_ARCHIVE_REOPEN_LINES: tuple[str, ...] = (
    "!.agent/runtime/",
    ".agent/runtime/*",
    "!.agent/runtime/memory/",
    ".agent/runtime/memory/*",
    "!.agent/runtime/memory/archive/",
)


def ensure_destination_projections_ignored(
    project_root: Path,
    dry_run: bool = False,
    motor_root: Path | None = None,
) -> list[str]:
    """Idempotently ensure regenerable projections are gitignored in the destination.

    Before: project_root is the destination repo root (may lack .gitignore).
    During: appends a managed block with any missing PROJECTIONS_GITIGNORE_ENTRIES
            plus DESTINATION_ONLY_PROJECTION_ENTRIES; lines already present
            (managed block or user's own) are not duplicated. When motor_root is
            provided and resolves to project_root (the motor itself, which
            versions .agent/collaboration/ for dogfooding and manages its own
            .gitignore), this is a no-op and nothing is added.
    After: returns the list of entries added (empty when everything was covered).
           Also appends MEMORY_ARCHIVE_REOPEN_LINES (separate from the managed
           block) so that the canonical memory archive at .agent/runtime/memory/
           is visible to git despite the blanket .agent/runtime/ on top.
    """
    if motor_root is not None and project_root.resolve() == motor_root.resolve():
        return []
    entries = PROJECTIONS_GITIGNORE_ENTRIES + DESTINATION_ONLY_PROJECTION_ENTRIES
    gitignore = project_root / ".gitignore"
    existing = (
        gitignore.read_text(encoding="utf-8", errors="replace").splitlines()
        if gitignore.exists()
        else []
    )
    existing_set = {line.strip() for line in existing}
    missing = [e for e in entries if e not in existing_set]
    if not missing and not any(
        e not in existing_set for e in MEMORY_ARCHIVE_REOPEN_LINES
    ):
        return []
    if dry_run:
        missing_reopen = [
            e for e in MEMORY_ARCHIVE_REOPEN_LINES if e not in existing_set
        ]
        added = missing + missing_reopen
        print(f"[DRY-RUN] Would add to .gitignore: {', '.join(added)}")
        return added
    _require_no_link_at(project_root, gitignore, rel=Path(".gitignore"))
    block = [""] if existing and existing[-1].strip() else []
    if PROJECTIONS_GITIGNORE_MARKER not in existing_set:
        block.append(PROJECTIONS_GITIGNORE_MARKER)
    block.extend(missing)
    with gitignore.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(block) + "\n")
    print(f"[INSTALL] .gitignore: added projection entries: {', '.join(missing)}")
    # WOT-2026-059f: append MEMORY_ARCHIVE_REOPEN_LINES AFTER the managed block
    # so the chain (negate dir -> exclude contents -> negate sub-dir) lands in
    # the right order inside .gitignore.
    existing = (
        gitignore.read_text(encoding="utf-8", errors="replace").splitlines()
        if gitignore.exists()
        else []
    )
    existing_set = {line.strip() for line in existing}
    missing_reopen = [e for e in MEMORY_ARCHIVE_REOPEN_LINES if e not in existing_set]
    if missing_reopen:
        with gitignore.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write("\n".join(missing_reopen) + "\n")
        print(
            f"[INSTALL] .gitignore: added memory archive reopen lines: "
            f"{', '.join(missing_reopen)}"
        )
    return missing + missing_reopen


def _tracked_managed_projections(project_root: Path, git: str) -> list[str]:
    """Tracked files under the managed gitignore entries (single source with
    the block ensure_destination_projections_ignored writes)."""
    entries = PROJECTIONS_GITIGNORE_ENTRIES + DESTINATION_ONLY_PROJECTION_ENTRIES
    tracked: list[str] = []
    for entry in entries:
        proc = subprocess.run(  # noqa: S603
            [git, "-C", str(project_root), "ls-files", "--", entry],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            print(
                f"[UNTRACK] WARN: git ls-files failed for {entry}: "
                f"{proc.stderr.strip()[:200]}"
            )
            continue
        tracked.extend(line for line in proc.stdout.splitlines() if line.strip())
    return tracked


def untrack_ignored_projections(
    project_root: Path,
    dry_run: bool = False,
    motor_root: Path | None = None,
) -> list[str]:
    """WOT-2026-020t (BUG-1): opt-in untrack of already-tracked managed projections.

    A gitignore entry never UN-tracks what was committed before it existed, so a
    destination that versioned .agent/collaboration/ keeps publishing it (local
    absolute paths -> PII). This function is the ONLY untrack path and callers
    invoke it ONLY under the explicit --untrack-existing flag: the two
    ensure_destination_projections_ignored call-sites run unattended on
    install/sync, and an unconditional `git rm --cached` there would de-track
    published repos through the back door (hard design barrier of the ticket).

    Before: project_root is the destination root; the human explicitly passed
            --untrack-existing.
    During: no-op on the motor itself (identity check, dogfooding) and on roots
            without their own .git (git would walk up to a parent repo,
            WOT-2026-020r). Scope derives from PROJECTIONS_GITIGNORE_ENTRIES +
            DESTINATION_ONLY_PROJECTION_ENTRIES (single source with the managed
            gitignore block) resolved via `git ls-files`; removal uses
            `git rm --cached` (index only: worktree untouched, nothing
            committed -- the human decides the commit).
    After: returns the list of untracked paths (empty on any no-op). Idempotent:
           a second run finds nothing tracked and is a no-op.
    """
    if motor_root is not None and project_root.resolve() == motor_root.resolve():
        print("[UNTRACK] motor itself (dogfooding): no-op.")
        return []
    if not (project_root / ".git").exists():
        print(
            f"[UNTRACK] {project_root} has no .git of its own: no-op (WOT-2026-020r)."
        )
        return []
    git = shutil.which("git")
    if git is None:
        print("[UNTRACK] ERROR: git not found on PATH; nothing untracked.")
        return []
    tracked = _tracked_managed_projections(project_root, git)
    if not tracked:
        print("[UNTRACK] nothing tracked among managed projections: no-op.")
        return []
    if dry_run:
        print(f"[DRY-RUN] Would untrack {len(tracked)} file(s) (index only):")
        for f in tracked:
            print(f"  - {f}")
        return tracked
    proc = subprocess.run(  # noqa: S603
        [git, "-C", str(project_root), "rm", "--cached", "-q", "--", *tracked],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        print(
            f"[UNTRACK] ERROR: git rm --cached rc={proc.returncode}: "
            f"{proc.stderr.strip()[:300]}"
        )
        return []
    print(
        f"[UNTRACK] {len(tracked)} file(s) removed from the index "
        "(worktree intact, nothing committed):"
    )
    for f in tracked:
        print(f"  - {f}")
    return tracked


def read_json(path: Path) -> dict | None:
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        print(f"[WARN] Invalid JSON in {path}: {exc}")
        return None


def write_json(path: Path, payload: dict, dry_run: bool = False) -> None:
    if dry_run:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def read_manifest_allowlist(template_root: Path) -> set[str]:
    """
    Read MANIFEST.workspace and return set of allowed paths.

    Before: Manifest file may or may not exist at template_root/MANIFEST.workspace.
    During: Parses file, skipping comments and empty lines, stripping whitespace.
    After: Returns set of path strings, or empty set if file missing.

    Args:
        template_root: Root path of the template repository.

    Returns:
        Set of allowed path strings from the manifest.
    """
    manifest_path = template_root / MANIFEST_WORKSPACE
    if not manifest_path.exists():
        return set()

    allowed: set[str] = set()
    for line in manifest_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        # Skip comments and empty lines
        if not line or line.startswith("#"):
            continue
        allowed.add(line)

    return allowed


def get_manifest_version(agent_dir: Path) -> str | None:
    manifest = read_json(agent_dir / VERSION_MANIFEST_NAME)
    if not manifest:
        return None
    version = manifest.get("version")
    if isinstance(version, str) and version.strip():
        return version.strip()
    agent_core_version = manifest.get("agent_core_version")
    if isinstance(agent_core_version, str) and agent_core_version.strip():
        return agent_core_version.strip()
    return None


def get_motor_head_sha(motor_root: Path) -> str | None:
    """Return the motor's current HEAD commit sha, or None if unavailable.

    Before: motor_root is a path that may or may not be a git worktree
            (e.g. during tests, a plain tmp dir with no .git).
    During: Runs `git -C <motor_root> rev-parse HEAD`. Any failure (git
            not installed, not a repo, detached/corrupt state) is swallowed.
    After: Returns the 40-char sha string on success, None on any failure.
            NEVER raises -- this is best-effort metadata for the link file,
            not a gate.
    """
    try:
        result = subprocess.run(  # noqa: S603
            ["git", "-C", str(motor_root), "rev-parse", "HEAD"],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    sha = result.stdout.strip()
    return sha if sha else None


def is_preserved(rel_path: Path) -> bool:
    return bool(rel_path.parts) and rel_path.parts[0] in LOCAL_DIRS


def is_destination_owned(rel_path: Path) -> bool:
    """True if rel_path lives under a directory the destination owns.

    Before: rel_path is relative to the .agent/ root (same convention as
            is_preserved: is_in_allowlist prepends '.agent/', so the walk
            yields e.g. Path('planning/ticket_contracts.md')).
    During: Matches on parts[0] against DESTINATION_OWNED_DIRS.
    After:  Returns True for the directory itself and anything beneath it.
    """
    return bool(rel_path.parts) and rel_path.parts[0] in DESTINATION_OWNED_DIRS


def is_ignored(rel_path: Path) -> bool:
    return any(part in IGNORED_NAMES for part in rel_path.parts)


def is_in_allowlist(rel_path: Path, allowlist: set[str]) -> bool:
    """
    Check if a relative path is in the allowlist.

    Supports both exact matches and directory prefixes (e.g., 'skills/' matches 'skills/foo/bar.py').

    Args:
        rel_path: Relative path to check.
        allowlist: Set of allowed paths from MANIFEST.workspace.

    Returns:
        True if path is allowed, False otherwise.
    """
    normalized = rel_path.as_posix()
    candidates = {normalized}
    if normalized.startswith(".agent/"):
        candidates.add(normalized)
    else:
        candidates.add(f".agent/{normalized}")

    # Exact match
    for candidate in candidates:
        if candidate in allowlist:
            return True

    # Directory prefix match (e.g., 'skills/' matches 'skills/test.py')
    for candidate in candidates:
        for allowed in allowlist:
            if allowed.endswith("/") and candidate.startswith(allowed):
                return True
            if allowed.startswith(candidate.rstrip("/") + "/"):
                return True

    return False


def iter_canonical_entries(root: Path, include_ignored: bool = False) -> list[Path]:
    entries: list[Path] = []
    if not root.exists():
        return entries

    for item in root.rglob("*"):
        rel = item.relative_to(root)
        if is_preserved(rel):
            continue
        if not include_ignored and is_ignored(rel):
            continue
        entries.append(rel)

    return entries


def compact_paths(paths: Iterable[Path]) -> list[Path]:
    ordered = sorted(paths, key=lambda p: (len(p.parts), str(p)))
    compacted: list[Path] = []
    for rel in ordered:
        if any(
            rel == existing or rel.is_relative_to(existing) for existing in compacted
        ):
            continue
        compacted.append(rel)
    return compacted


def _expand_to_files(base: Path, rels: Iterable[Path]) -> list[Path]:
    """Expand directory entries of ``rels`` (relative to ``base``) into their files.

    Before: ``base`` is a directory; ``rels`` are paths relative to it (may be absent).
    During: read-only walk; a directory contributes every file beneath it, a file or a
            missing path contributes itself.
    After: sorted, de-duplicated list of relative paths (files, or the path itself
           when it is neither a directory nor a file on disk).
    """
    out: set[Path] = set()
    for rel in rels:
        target = base / rel
        if target.is_dir() and not target.is_symlink():
            out.update(p.relative_to(base) for p in target.rglob("*") if p.is_file())
        else:
            out.add(rel)
    return sorted(out)


def detect_destination_residues(
    source: Path, dest: Path, protected_out: list[Path] | None = None
) -> list[Path]:
    """
    Detect entries in dest that do not exist in source (potential residues).

    Before: source and dest are valid directory paths; INSTALLER_MANAGED_PATHS,
            LOCAL_DIRS and DESTINATION_OWNED_DIRS constants exist.
    During: Canonical entries are collected from both directories. Preserved
            (LOCAL_DIRS), installer-managed (INSTALLER_MANAGED_PATHS) and
            destination-owned (DESTINATION_OWNED_DIRS) entries are excluded
            before computing the diff. LOCAL_DIRS paths are never synced;
            INSTALLER_MANAGED_PATHS were deposited once and belong to the
            destination; DESTINATION_OWNED_DIRS hold content the destination
            produced and the motor does not ship. WOT-2026-140a: residues under
            PRUNE_PROTECTED_DIRS (``config/``, ``context/``) are dropped BEFORE
            compaction (so no collapsed ancestor can drag them back in); when
            ``protected_out`` is given they are appended to it, expanded to files.
    After: Returns sorted, compacted list of residue relative paths (never one
           under PRUNE_PROTECTED_DIRS).
    """
    source_entries = set(iter_canonical_entries(source, include_ignored=False))
    dest_entries = set(iter_canonical_entries(dest, include_ignored=True))
    residues = dest_entries - source_entries
    # Filter out installer-managed paths (deposited once, belong to destination).
    # Uses r.parts[0] to match both files (glossary.md) and directories (microagents/*)
    # against the INSTALLER_MANAGED_PATHS set. LOCAL_DIRS paths are already excluded
    # by iter_canonical_entries(); INSTALLER_MANAGED_PATHS are excluded here.
    residues = {r for r in residues if r.parts[0] not in INSTALLER_MANAGED_PATHS}
    # WOT-2026-053f: lo que el instalador escribe EN RUNTIME no es residuo -- lo
    # acaba de crear esta misma corrida. Se compara la ruta relativa COMPLETA
    # (no `parts[0]`, que para `config/...json` seria `config` y eximiria el
    # directorio entero). Sigue siendo SOBRESCRIBIBLE: esta exencion solo toca el
    # calculo de residuos, nunca la escritura, asi que el pin `motor_sha` se
    # actualiza en cada sync.
    residues = {
        r for r in residues if r.as_posix() not in INSTALLER_RUNTIME_WRITTEN_PATHS
    }
    # WOT-2026-024d: destination-owned content is never pruned. The motor ships NO
    # planning artifact at all since WOT-2026-024h (it used to ship
    # .agent/planning/ticket_contracts.md), so EVERY Contract Formation artifact the
    # destination produced (ticket_contracts, repo_charter, plan_graph, decisions,
    # evidence_catalog) is absent from source_entries and would otherwise be deleted
    # by the strict --sync. Retiring the seed made this filter MORE load-bearing, not
    # less: ticket_contracts.md moved from "shipped" to "looks like a residue".
    # The git-tracked fail-safe does not cover them: a destination that
    # gitignores .agent/ has them untracked (measured: Upscaler, 4 files).
    residues = {r for r in residues if not is_destination_owned(r)}
    # Also exclude bootstrap-specific paths (full path matching, not just r.parts[0])
    residues = {r for r in residues if r.as_posix() not in INSTALLER_BOOTSTRAP_PATHS}
    # WOT-2026-140a: la configuracion y el contexto del destino NO se podan, sea cual
    # sea el fichero (clase, no lista): `project-map.json`, `destination_profile.json`,
    # `*.local.json` y los `.bak` de la migracion eran todos victimas medidas. Va ANTES
    # de `compact_paths`: filtrar despues dejaria que un ancestro colapsado (`config`,
    # `context`) arrastrase de nuevo lo protegido (la trampa de 053f, abajo).
    # Sin distinguir mayusculas: NTFS (y APFS) resuelven `Config` y `config` al mismo
    # directorio, asi que un residuo bajo `.agent/Config/` es de la clase igualmente.
    protected_dirs = {d.lower() for d in PRUNE_PROTECTED_DIRS}
    class_protected = {r for r in residues if r.parts[0].lower() in protected_dirs}
    residues = residues - class_protected
    if protected_out is not None:
        protected_out.extend(_expand_to_files(dest, class_protected))
    compacted = compact_paths(residues)
    # WOT-2026-053f (segunda mitad del defecto, y la mas peligrosa): `compact_paths`
    # COLAPSA hijos en su ancestro, asi que si todos los hermanos de `config/` son
    # residuo, el resultado es la ENTRADA `config` -- y podar `config` se lleva por
    # delante el link exento, deshaciendo el filtro de arriba. Medido: el sync del
    # test hermano imprimia `[PRUNED] config`, no `[PRUNED] config/motor_...json`.
    # Filtrar solo por ruta exacta era necesario pero NO suficiente: hay que impedir
    # tambien que un ANCESTRO de una ruta exenta sobreviva a la compactacion.
    #
    # NO basta con DESCARTAR el ancestro: eso protegeria `config/` ENTERO y dejaria
    # sin podar residuos legitimos que vivan ahi (medido: con residuos
    # `['config', 'otro/basura.txt']`, descartar el ancestro salvaba `otro/basura.txt`
    # pero perdonaba todo `config/`). Lo correcto es RE-EXPANDIR ese ancestro en sus
    # hijos reales y podarlos todos MENOS el exento, de modo que la exencion sea
    # quirurgica y el prune siga haciendo su trabajo.
    protected = {Path(p) for p in INSTALLER_RUNTIME_WRITTEN_PATHS}
    result: list[Path] = []
    for r in compacted:
        covered = [p for p in protected if p == r or p.is_relative_to(r)]
        if not covered:
            result.append(r)
            continue
        if r in protected:
            continue  # la propia ruta exenta: no se poda
        # `r` es un ANCESTRO de algo exento: re-expandir en sus hijos reales.
        for child in sorted((dest / r).rglob("*")):
            if not child.is_file():
                continue
            rel = child.relative_to(dest)
            if rel.as_posix() in INSTALLER_RUNTIME_WRITTEN_PATHS:
                continue
            result.append(rel)
    return sorted(set(result))


def ensure_parent_dirs(path: Path, dry_run: bool) -> None:
    if path.exists():
        if path.is_file() or path.is_symlink():
            if dry_run:
                return
            path.unlink()
        else:
            return

    if dry_run:
        return
    path.mkdir(parents=True, exist_ok=True)


def _atomic_copy(src: Path, dst: Path) -> None:
    """Copy ``src`` over ``dst`` through a sibling temp file and ``os.replace``.

    Before: ``src`` is a readable file; ``dst``'s parent may not exist yet.
    During: creates the parent, copies (metadata included) to ``<dst>.sync-tmp`` and
            swaps it in, so a crash never leaves ``dst`` half-written. A leftover
            temp file is removed on failure.
    After: ``dst`` holds ``src``'s bytes; raises ``OSError`` if the swap fails.
    """
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".sync-tmp")
    try:
        shutil.copy2(src, tmp)
        os.replace(tmp, dst)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


def classify_copy(child_rel: Path, src: Path, dst: Path) -> tuple[str, str]:
    """Decide what copying ``src`` to ``dst`` means (WOT-2026-140a): the one place
    where the per-path policy lives, shared by the plan and by the real copy.

    Before: ``child_rel`` is relative to the ``.agent/`` root (same convention as
            ``is_preserved``); ``src`` exists; ``dst`` may or may not.
    During: read-only. DESTINATION_ONLY_FILES are never copied; a present
            NOCLOBBER / destination-owned file is protected; an absent
            destination-owned one is not deposited (what the motor holds there are its
            own untracked papers); any other absent one is a COPY;
            byte-identical is SAME; anything else is an UPDATE (announcing its backup
            for BACKUP_ON_UPDATE_FILES).
    After: returns ``(action, reason)`` with action in COPY / UPDATE / SAME / PROTECT.
    """
    rel = child_rel.as_posix()
    if rel in DESTINATION_ONLY_FILES:
        return "PROTECT", "destination-only: nunca se copia"
    present = dst.exists() or dst.is_symlink()
    if present and rel in DESTINATION_NOCLOBBER_FILES:
        return "PROTECT", "no-clobber: propiedad del destino"
    if is_destination_owned(child_rel):
        if present:
            return "PROTECT", "destination-owned: no-clobber"
        return "PROTECT", "destination-owned: el motor no deposita nada aqui"
    if not present:
        return "COPY", "el destino no lo tiene"
    try:
        if dst.is_file() and filecmp.cmp(src, dst, shallow=False):
            return "SAME", "identico"
    except OSError:
        pass
    if rel in BACKUP_ON_UPDATE_FILES:
        return "UPDATE", f"difiere; backup -> {PLAN_BACKUP_PLACEHOLDER}/{rel}"
    return "UPDATE", "difiere"


def is_link_like(path: Path) -> bool:
    """True when ``path`` is a symlink or an NTFS junction (any reparse point).

    Before: ``path`` may or may not exist.
    During: ``Path.is_symlink`` is False for a junction, so the Windows reparse-point
            attribute is read from ``os.lstat`` as well (no Python 3.12-only API).
    After: False for a missing path or an unreadable one (the caller's own check of
           existence/type then decides); never raises.
    """
    try:
        if path.is_symlink():
            return True
        return bool(
            getattr(os.lstat(path), "st_file_attributes", 0) & _REPARSE_POINT_ATTR
        )
    except OSError:
        return False


def link_in_chain(base: Path, rel: Path) -> Path | None:
    """First symlink / junction on the way from ``base`` down to ``rel`` (WOT-2026-148a).

    Before: ``base`` is the destination ``.agent/`` (it may itself be a link on
            purpose: only components BELOW it are judged); ``rel`` is relative to it.
    During: read-only, one ``lstat`` per ANCESTOR of ``rel`` (the last component is not
            judged: a file link there is replaced, not followed, and a residue that is
            itself a link is removed as a link). Stops at the first missing component.
    After: the offending path, or None when every ancestor is a real directory.
    """
    parts = rel.parts[:-1]
    for depth in range(1, len(parts) + 1):
        candidate = base.joinpath(*parts[:depth])
        if not os.path.lexists(candidate):
            return None
        if is_link_like(candidate):
            return candidate
    return None


def _require_no_link_in_chain(base: Path, rel: Path) -> None:
    """Refuse (``OSError``) to write under ``base`` through a link ancestor of ``rel``.

    Before: ``base`` is the destination ``.agent/``; ``rel`` is the path about to be
            written, relative to it.
    During: ``link_in_chain``; defence in depth behind preflight P4.
    After: returns None when the path is reachable without crossing a link; raises
           ``OSError`` naming the link otherwise (nothing was written).
    """
    bad = link_in_chain(base, rel)
    if bad is not None:
        raise OSError(
            f"{bad} es un symlink o junction: no se escribe a traves de el ({rel.as_posix()})"
        )


def _require_no_link_at(base: Path, target: Path, rel: Path) -> None:
    """Refuse (``OSError``) when ``target`` (and any ancestor above ``base``) is a
    symlink or junction.

    Before: ``base`` is the destination ``.agent/``; ``target`` is the absolute
            path about to be written; ``rel`` is the ``base``-relative path used
            in the error message.
    During: checks ``is_link_like`` on ``target`` and on every ancestor of ``target``
            that is BELOW ``base`` (the chain). ``link_in_chain`` covers the chain but
            not the target itself; this function covers both in one call.
    After: returns None when clean; raises ``OSError`` naming the offending link when
           found. Nothing is written.
    """
    _require_no_link_in_chain(base, rel)
    if is_link_like(target):
        raise OSError(
            f"{target} es un symlink o junction: no se escribe a traves de "
            f"el ({rel.as_posix()})"
        )


def _remove_link(path: Path) -> None:
    """Remove the symlink / junction ``path`` itself, never what it points at.

    Before: ``path`` is link-like (``is_link_like``).
    During: ``os.unlink`` (file links, POSIX and Windows directory symlinks); where it
            refuses (an NTFS junction) ``os.rmdir`` drops only the reparse point.
    After: the link is gone and its target is untouched; ``OSError`` if neither works.
    """
    try:
        os.unlink(path)
    except OSError:
        os.rmdir(path)


def remove_backup_dir(root: Path, candidate: Path) -> bool:
    """Delete ``candidate`` only when it is a real backup stamp directly under ``root``.

    Before: ``root`` is ``<.agent>/runtime/sync_backups``; ``candidate`` is any path.
    During: refuses (returns False, deletes nothing) unless ``root`` and ``candidate``
            are not links (symlink OR junction), ``candidate`` is a directory named
            like a backup stamp, and its RESOLVED parent is the resolved ``root`` (so
            a link or junction that points outside is never followed). Then removes
            the tree.
    After: True when removed; False when refused or on ``OSError`` (which is reported).
    """
    try:
        if is_link_like(root) or is_link_like(candidate) or not candidate.is_dir():
            return False
        if not _BACKUP_STAMP_RE.match(candidate.name):
            return False
        if candidate.resolve(strict=True).parent != root.resolve(strict=True):
            return False
        shutil.rmtree(candidate)
    except OSError as exc:
        print(f"[WARN] backup retention could not remove {candidate}: {exc}")
        return False
    return True


def _stamp_sort_key(name: str) -> tuple[str, int]:
    """Chronological key for a backup stamp name (``20260101T000000Z`` / ``...-N``).

    Before: ``name`` matches ``_BACKUP_STAMP_RE``.
    During: splits the UTC second from the numeric collision suffix (none = 1).
    After: ``(second, suffix)``; a lexicographic sort would put ``-10`` before ``-2``.
    """
    match = _BACKUP_STAMP_RE.match(name)
    if match is None:
        return (name, 0)
    return (match.group(1), int(match.group(2) or 1))


class SyncBackup:
    """Backups of the destination files a sync replaces (WOT-2026-140a).

    Before: ``project_agent`` is the destination ``.agent/``; nothing is created until
            the first ``save``.
    During: ``save`` copies the CURRENT destination file to
            ``runtime/sync_backups/<UTC stamp>/<rel>`` (atomic; one stamp directory per
            sync, suffixed ``-N`` if the second is taken). ``apply_retention`` keeps the
            newest SYNC_BACKUP_KEEP stamps and deletes older ones only through
            ``remove_backup_dir``.
    After: the original bytes survive under ``runtime/``, which the sync neither copies
           nor prunes; ``saved`` lists every backup written by this run.
    """

    def __init__(self, project_agent: Path) -> None:
        """Remember where the backups go; touch nothing.

        Before: ``project_agent`` is the destination ``.agent/`` (it may not exist).
        During: only derives ``root`` = ``<.agent>/runtime/sync_backups``.
        After: ``stamp_dir`` is None and ``saved`` is empty until the first ``save``.
        """
        self.root = project_agent / SYNC_BACKUP_REL
        self.stamp_dir: Path | None = None
        self.saved: list[Path] = []

    def chain_problem(self) -> str | None:
        """Say why the backup location cannot be trusted, or None when it can.

        Before: none; works on a missing chain too.
        During: read-only. ``runtime`` and ``runtime/sync_backups`` must each be a real
                directory when they exist -- not a file, symlink or junction, which
                would send the backups (and the retention deletes) somewhere else.
        After: a human-readable reason, or None (a missing chain is fine: it is created).
        """
        for path, rel in (
            (self.root.parent, SYNC_BACKUP_REL.parent.as_posix()),
            (self.root, SYNC_BACKUP_REL.as_posix()),
        ):
            if (path.exists() or path.is_symlink()) and (
                is_link_like(path) or not path.is_dir()
            ):
                return f"{rel} existe y no es un directorio real (archivo, symlink o junction)"
        return None

    def _ensure_stamp_dir(self) -> Path:
        """Create (once) this run's stamp directory and return it.

        Before: ``chain_problem`` is None (the preflight checks it).
        During: stamp = UTC second; a taken name gets ``-2``, ``-3``... appended.
        After: the directory exists and is cached in ``stamp_dir``; raises ``OSError``
               if the chain is untrustworthy or the directory cannot be created.
        """
        if self.stamp_dir is None:
            problem = self.chain_problem()
            if problem is not None:
                raise OSError(f"backup location refused: {problem}")
            base = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            candidate = self.root / base
            attempt = 1
            while candidate.exists():
                attempt += 1
                candidate = self.root / f"{base}-{attempt}"
            candidate.mkdir(parents=True)
            self.stamp_dir = candidate
        return self.stamp_dir

    def save(self, rel: Path, current: Path) -> Path:
        """Copy the destination's CURRENT ``current`` to ``<stamp>/<rel>``.

        Before: ``current`` is an existing destination file; ``rel`` is ``.agent/``-relative.
        During: atomic copy (temp file + ``os.replace``) into this run's stamp directory.
        After: returns the backup path, also appended to ``saved`` and printed as
               ``[BACKUP]``; raises ``OSError`` if it cannot be written.
        """
        target = self._ensure_stamp_dir() / rel
        _atomic_copy(current, target)
        self.saved.append(target)
        print(f"[BACKUP] {rel.as_posix()} -> {target}")
        return target

    def apply_retention(self, keep: int = SYNC_BACKUP_KEEP) -> list[Path]:
        """Keep the newest ``keep`` stamp directories and delete the older ones.

        Before: none; a missing or untrustworthy chain makes it a no-op.
        During: orders stamps by (UTC second, numeric ``-N`` suffix) so ``-10`` sorts
                after ``-2``; only names matching the stamp pattern are candidates and
                each goes through ``remove_backup_dir`` (resolved-parent containment).
        After: returns the removed paths; foreign entries are never touched.
        """
        removed: list[Path] = []
        if self.chain_problem() is not None or not self.root.is_dir():
            return removed
        stamps = sorted(
            (p.name for p in self.root.iterdir() if _BACKUP_STAMP_RE.match(p.name)),
            key=_stamp_sort_key,
        )
        removed.extend(
            self.root / name
            for name in stamps[: max(len(stamps) - keep, 0)]
            if remove_backup_dir(self.root, self.root / name)
        )
        if removed:
            print(f"[BACKUP] retention: removed {len(removed)} old backup set(s)")
        return removed


def _copy_one_file(
    src: Path,
    rel: Path,
    dst: Path,
    dry_run: bool,
    plan: list[tuple[str, str, str]] | None,
    quiet: bool,
    backup: SyncBackup | None,
) -> list[Path]:
    """Apply ``classify_copy`` to one file: record it in ``plan`` and, unless dry-run,
    do it.

    Before: ``src`` is a file under the template; ``rel`` is its ``.agent/``-relative path.
    During: PROTECT and SAME touch nothing; COPY/UPDATE write ``dst`` atomically (an
            UPDATE of a BACKUP_ON_UPDATE_FILES file saves the original first). ``quiet``
            silences the [SKIP] lines (used by the read-only planning pass).
    After: returns ``[rel]`` when a write happened (or would, in dry-run), else ``[]``.
    """
    action, reason = classify_copy(rel, src, dst)
    if plan is not None:
        plan.append((action, rel.as_posix(), reason))
    if action == "PROTECT":
        if not quiet:
            if reason.startswith("destination-only"):
                print(f"[SKIP] Destination-only path never copied: {rel.as_posix()}")
            elif dst.exists() or dst.is_symlink():
                print(
                    f"[SKIP] Destination-owned path already exists (no-clobber): "
                    f"{rel.as_posix()}"
                )
            else:
                print(f"[SKIP] Destination-owned path not deposited: {rel.as_posix()}")
        return []
    if action == "SAME":
        return []
    if dry_run:
        return [rel]
    base = dst
    for _ in rel.parts:
        base = base.parent
    _require_no_link_in_chain(base, rel)
    if (
        action == "UPDATE"
        and backup is not None
        and rel.as_posix() in BACKUP_ON_UPDATE_FILES
    ):
        backup.save(rel, dst)
    _atomic_copy(src, dst)
    return [rel]


def _copy_allowlisted_dir(
    source_dir: Path,
    dest_dir: Path,
    source_root: Path,
    dest_root: Path,
    allowlist: set[str] | None,
    dry_run: bool,
    plan: list[tuple[str, str, str]] | None = None,
    quiet: bool = False,
    backup: SyncBackup | None = None,
) -> list[Path]:
    """Recursively copy files from source_dir checking each child against allowlist.

    Before: source_dir exists and passes the first-level allowlist check.
            dest_dir parent directories exist. ``allowlist`` None = legacy copy-all.
    During: Walks all children of source_dir. For each, verifies against allowlist
            via is_in_allowlist(). Skips preserved/ignored paths and non-allowlisted
            children with a [SKIP] message. Every file goes through ``_copy_one_file``
            (WOT-2026-140a: per-path policy, atomic write, backup of what is replaced).
    After: Returns list of all relative paths whose files were (or, in dry-run, would
           be) written. Protected and byte-identical files are not in the list.
    """
    copied: list[Path] = []
    for disk_path in source_dir.rglob("*"):
        child_rel = disk_path.relative_to(source_root)
        if is_preserved(child_rel) or is_ignored(child_rel):
            continue
        if allowlist is not None and not is_in_allowlist(child_rel, allowlist):
            if not quiet:
                if dry_run:
                    print(
                        f"[DRY-RUN] Would skip unauthorized path: {child_rel.as_posix()}"
                    )
                else:
                    print(
                        f"[SKIP] Unauthorized path outside allowlist: {child_rel.as_posix()}"
                    )
            continue
        if disk_path.is_dir():
            if not dry_run and not is_destination_owned(child_rel):
                _require_no_link_in_chain(dest_root, child_rel)
                (dest_root / child_rel).mkdir(parents=True, exist_ok=True)
            continue
        copied.extend(
            _copy_one_file(
                disk_path,
                child_rel,
                dest_root / child_rel,
                dry_run,
                plan,
                quiet,
                backup,
            )
        )
    return copied


def copy_tree(  # noqa: C901 - allowlist-aware sync needs explicit branch handling
    source: Path,
    dest: Path,
    dry_run: bool = False,
    allowlist: set[str] | None = None,
    plan: list[tuple[str, str, str]] | None = None,
    quiet: bool = False,
    backup: SyncBackup | None = None,
) -> list[Path]:
    """
    Copy tree from source to dest, respecting allowlist if provided.

    Before: source directory exists; allowlist may be None (copy all non-ignored).
    During: Iterates source items, skips preserved/ignored paths, checks allowlist.
            Directories are walked recursively and each file goes through
            ``classify_copy`` (WOT-2026-140a): DESTINATION_ONLY_FILES are never
            copied, NOCLOBBER files that exist are kept, destination-owned ones are
            neither written nor created, identical files are left alone, the rest is
            written atomically. A destination FILE sitting where a destination-owned
            directory would go is kept. Non-allowlisted
            children are skipped with a [SKIP] message (no RuntimeError raised).
            ``plan`` receives one ``(action, rel, reason)`` per file seen; ``quiet``
            silences the per-file messages (read-only planning pass); ``backup`` saves
            the original of every BACKUP_ON_UPDATE_FILES file before replacing it.
    After: Returns list of relative paths written (or that would be, in dry-run).

    Args:
        source: Source directory root.
        dest: Destination directory root.
        dry_run: If True, simulate without modifying filesystem.
        allowlist: Set of allowed paths from MANIFEST.workspace, or None for legacy behavior.
        plan: Optional out-list of ``(action, rel, reason)`` entries.
        quiet: Suppress [SKIP] / [DRY-RUN] per-path messages.
        backup: Optional SyncBackup used for BACKUP_ON_UPDATE_FILES updates.

    Returns:
        List of relative paths that were copied.
    """
    copied: list[Path] = []
    if not source.exists():
        return copied

    for item in source.iterdir():
        rel = item.relative_to(source)
        if is_preserved(rel) or is_ignored(rel):
            continue

        # Check allowlist if provided
        if allowlist is not None and not is_in_allowlist(rel, allowlist):
            if not quiet:
                if dry_run:
                    print(f"[DRY-RUN] Would skip unauthorized path: {rel.as_posix()}")
                else:
                    print(
                        f"[SKIP] Unauthorized path outside allowlist: {rel.as_posix()}"
                    )
            continue

        dst_item = dest / item.name

        if item.is_dir():
            if (
                not dry_run
                and dst_item.exists()
                and dst_item.is_file()
                and not is_destination_owned(rel)
            ):
                dst_item.unlink()
            copied.extend(
                _copy_allowlisted_dir(
                    item,
                    dst_item,
                    source,
                    dest,
                    allowlist,
                    dry_run,
                    plan,
                    quiet,
                    backup,
                )
            )
            continue

        if not dry_run:
            if dst_item.exists() and dst_item.is_dir():
                shutil.rmtree(dst_item)
            ensure_parent_dirs(dst_item.parent, dry_run=False)
        copied.extend(_copy_one_file(item, rel, dst_item, dry_run, plan, quiet, backup))

    return copied


def _select_residues_interactive(residues: list[Path]) -> list[Path]:
    """Interactive selection of residues to prune."""
    print("\n[PRUNE] Residues detected:")
    for idx, rel in enumerate(residues, start=1):
        print(f"  {idx}. {rel.as_posix()}")
    try:
        answer = (
            input("\nClean which residues? [all/comma-list/none]: ").strip().lower()
        )
    except (EOFError, KeyboardInterrupt):
        print("[PRUNE] Cancelled.")
        return []

    if not answer or answer in {"none", "no", "n"}:
        return []
    if answer == "all":
        return residues

    indices: list[int] = []
    for chunk in answer.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        if not chunk.isdigit():
            print(f"[WARN] Ignoring invalid residue index: {chunk}")
            continue
        idx = int(chunk)
        if 1 <= idx <= len(residues):
            indices.append(idx)
    return [residues[i - 1] for i in sorted(set(indices))]


def _prune_selected_residues(
    dest: Path, selected: list[Path], dry_run: bool
) -> list[Path]:
    """Prune the selected residues, never through a symlink or junction (WOT-2026-148a).

    Before: ``dest`` is the destination ``.agent/``; ``selected`` are residues relative
            to it (the plan already refused links at preflight P4).
    During: a residue with a link ANCESTOR is skipped with a [REFUSED] line (deleting
            it would delete a file elsewhere); a residue that IS a link is removed as
            a link (``_remove_link``); a real directory goes through ``shutil.rmtree``
            and any other path through ``unlink``.
    After: returns the residues removed (or, in dry-run, that would be); refused ones
           are not in the list and nothing outside the destination was touched.
    """
    removed: list[Path] = []
    for rel in selected:
        target = dest / rel
        bad = link_in_chain(dest, rel)
        if bad is not None:
            print(
                f"[REFUSED] prune through a symlink or junction "
                f"({bad.relative_to(dest).as_posix()}): {rel.as_posix()}"
            )
            continue
        if dry_run:
            print(f"[DRY-RUN] Would prune: {rel.as_posix()}")
            removed.append(rel)
            continue

        if is_link_like(target):
            _remove_link(target)
        elif target.is_dir():
            shutil.rmtree(target)
        elif target.exists():
            target.unlink()
        removed.append(rel)
        print(f"[PRUNED] {rel.as_posix()}")

    return removed


def _git_tracked_relpaths(repo_root: Path) -> set[str] | None:
    """Return git-tracked paths (repo-relative posix) under repo_root.

    Before: repo_root is a directory path.
    During: If repo_root is not a git repo, returns an empty set (nothing tracked).
            Otherwise runs ``git ls-files`` and parses the NUL-separated output.
    After: Returns the tracked set, or None if tracked status cannot be
           determined (git binary missing or command failed). Callers must treat
           None as "do not prune" (fail-safe).
    """
    if not (repo_root / ".git").exists():
        return set()
    git_exe = shutil.which("git")
    if not git_exe:
        return None
    try:
        result = subprocess.run(  # noqa: S603
            [git_exe, "-C", str(repo_root), "ls-files", "-z"],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return {entry for entry in result.stdout.split("\0") if entry}


def _filter_git_tracked_residues(
    repo_root: Path,
    agent_dir: Path,
    residues: list[Path],
    plan: list[tuple[str, str, str]] | None = None,
) -> list[Path]:
    """Return only the residues that are safe to prune (not git-tracked).

    Contract (WOT-2026-003d): the installer must never prune a path that git
    tracks in the destination, whether or not it is in MANIFEST.workspace. This
    protects destino-keep deliverables (e.g. .agent/docs/) that the manifest does
    not list. Fail-safe: if tracked status cannot be determined, nothing is
    pruned. Prints an auditable line per protected path.

    WOT-2026-140a: when ``plan`` is given, each protected path is recorded as
    ``PROTECT`` and an undeterminable git status as a ``NOTE`` (PRUNE=0), so the
    dry-run plan shows the fail-safe instead of only printing a warning.
    """
    tracked = _git_tracked_relpaths(repo_root)
    if tracked is None:
        print(
            "[WARN] cannot determine git-tracked status (git unavailable); "
            "skipping residue prune for safety (WOT-2026-003d fail-safe)"
        )
        if plan is not None:
            plan.append(("NOTE", "-", "git no determinable: PRUNE=0 (fail-safe)"))
        return []
    safe: list[Path] = []
    for rel in residues:
        repo_rel = (agent_dir / rel).relative_to(repo_root).as_posix()
        is_tracked = repo_rel in tracked or any(
            entry.startswith(repo_rel + "/") for entry in tracked
        )
        if is_tracked:
            print(
                f"[SKIP] residue is git-tracked (destino-keep), not pruning: {repo_rel}"
            )
            if plan is not None:
                plan.append(("PROTECT", rel.as_posix(), "git-tracked residue"))
        else:
            safe.append(rel)
    return safe


def prune_residues(
    dest: Path, residues: list[Path], dry_run: bool, interactive: bool
) -> list[Path]:
    if not residues:
        return []

    # WOT-2026-003d: never prune git-tracked destino paths. dest is <destino>/.agent,
    # so its parent is the destination repo root.
    residues = _filter_git_tracked_residues(dest.parent, dest, residues)
    if not residues:
        return []

    selected = residues
    if interactive and not dry_run:
        selected = _select_residues_interactive(residues)
        if not selected:
            return []

    return _prune_selected_residues(dest, selected, dry_run)


def _hooks_payload_problem(payload: object) -> str | None:
    """Return why ``payload`` is not a valid hooks_config.json, or None if it is.

    Before: ``payload`` is whatever ``json.loads`` produced (or None).
    During: pure check; a dict with ``version`` (str) and ``enabled`` (bool).
    After: None when valid, else the text that follows ``hooks_config.json `` in the
           [ERROR] line (identical to the messages the installer always printed).
    """
    if not payload or not isinstance(payload, dict):
        return "is not a valid dict"
    for field_name, expected_type in (("version", str), ("enabled", bool)):
        if field_name not in payload:
            return f"missing required field: {field_name}"
        if not isinstance(payload[field_name], expected_type):
            return (
                f"field '{field_name}' has type {type(payload[field_name]).__name__}, "
                f"expected {expected_type.__name__}"
            )
    return None


def ensure_hooks_config_integrity(agent_dir: Path, dry_run: bool = False) -> bool:
    """
    Validate hooks_config.json structural and semantic integrity.

    Before: ``agent_dir`` is the destination ``.agent/``; the file may be missing.
    During: read-only; prints the reason when a check fails.
    After: True when valid (or, in dry-run, when it simply does not exist yet); False
           otherwise. Never writes.

    Checks:
    - File exists and is valid JSON
    - Root is a dict
    - Has required fields: "version" (string), "enabled" (bool)
    - Does NOT modify any fields (validation only)

    Returns False if validation fails (no drift allowed).
    """
    hooks_config = agent_dir / HOOKS_CONFIG_REL
    payload = read_json(hooks_config)
    if payload is None and dry_run and not hooks_config.exists():
        print(f"[DRY-RUN] hooks_config.json would be created at {hooks_config}")
        return True

    problem = _hooks_payload_problem(payload)
    if problem is not None:
        print(f"[ERROR] hooks_config.json {problem}")
        return False

    # All checks passed
    return True


def flip_profile_in_destination(
    project_agent: Path,
    dry_run: bool = False,
    backup: SyncBackup | None = None,
) -> None:
    """
    Ensure the active_profile in agents.json is set to 'host-project' at destination.

    Before: The template has 'active_profile': 'engine-dev'.
    During: If CWD is the destination project, we update it to 'host-project' to flip profile.
            WOT-2026-140a: when ``backup`` is given (a sync over an agents.json the
            destination already owned) the original is saved before it is rewritten.
    After: Destination project has the host-project profile.
    """
    config_file = project_agent / "config" / "agents.json"
    if not config_file.exists():
        return
    try:
        content = config_file.read_text(encoding="utf-8")
        payload = json.loads(content)
        if payload.get("active_profile") == "engine-dev":
            if dry_run:
                print(
                    "[DRY-RUN] Would flip active_profile in agents.json to 'host-project'"
                )
                return
            if backup is not None:
                backup.save(Path("config") / "agents.json", config_file)
            payload["active_profile"] = "host-project"
            tmp = config_file.with_name(config_file.name + ".sync-tmp")
            try:
                tmp.write_text(
                    json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8",
                )
                os.replace(tmp, config_file)
            except OSError:
                tmp.unlink(missing_ok=True)
                raise
            print("[INFO] Flipped destination active_profile to 'host-project'")
    except Exception as e:
        print(f"[WARN] Failed to flip active_profile in {config_file}: {e}")


class MotorLinkUnreadableError(Exception):
    """The existing motor_destination_link.json cannot be read, so its prefix is unknown."""


class MotorCheckoutError(Exception):
    """The motor path is not a usable non-bare Git checkout for a destination link."""


def _ensure_non_bare_motor_checkout(motor_root: Path) -> Path:
    """Resolve and validate the motor as a non-bare Git checkout.

    Before: ``motor_root`` identifies the motor used to write or refresh a link.
    During: Ask Git whether the path is bare; any unavailable or failed check is
        rejected with the same actionable typed error as a bare repository.
    After: Return the resolved motor path when Git explicitly reports ``false``.
    """
    message = (
        "el link debe apuntar a un checkout no bare (WOT-2026-224a); "
        "ejecuta install/sync desde un checkout no bare"
    )
    try:
        resolved = motor_root.resolve()
        git_exe = shutil.which("git")
        if git_exe is None:
            raise MotorCheckoutError(message)
        result = subprocess.run(  # noqa: S603
            [
                git_exe,
                "-C",
                str(resolved),
                "rev-parse",
                "--is-bare-repository",
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        raise MotorCheckoutError(message) from exc
    if result.returncode != 0 or result.stdout.strip().lower() != "false":
        raise MotorCheckoutError(message)
    return resolved


def _read_motor_link(link_file: Path):
    """``runtime.motor_link.read_motor_link`` loaded by path from this motor.

    Loaded from ``TEMPLATE_ROOT`` (the motor this script belongs to), not through
    ``sys.path``: a ``runtime`` module already imported from somewhere else must not
    answer for the link reader. A motor without the helper fails loudly
    (``ImportError`` or ``FileNotFoundError``):
    degrading to "no prefix" is the bug this reader exists to prevent.
    """
    import importlib.util

    module_path = TEMPLATE_ROOT / "runtime" / "motor_link.py"
    spec = importlib.util.spec_from_file_location("_motor_link_runtime", module_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {module_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.read_motor_link(link_file)


def _link_prefix_problem(link_file: Path, ticket_prefix: str | None) -> str | None:
    """Message when a sync without ``--prefix`` would have to overwrite an unreadable link.

    Before: ``link_file`` is the destination's motor_destination_link.json (may not exist).
    During: reads it once (BOM tolerated). Writes nothing.
    After: None when a ``--prefix`` was given, the link is missing, or it is readable;
           otherwise the P7 message naming the cause and the two ways out.
    """
    if ticket_prefix is not None:
        return None
    result = _read_motor_link(link_file)
    if result.state == "OK":
        payload = result.data
        existing = payload.get("ticket_prefix")
        if existing is not None and not isinstance(existing, str):
            return (
                f"P7: motor_destination_link.json ilegible en {link_file} "
                f"(ticket_prefix no es string: {type(existing).__name__}): "
                "no se puede conservar su ticket_prefix; repara el fichero o "
                "pasa --prefix <PREFIJO>"
            )
        return None
    if result.state != "UNREADABLE":
        return None
    return (
        f"P7: motor_destination_link.json ilegible en {link_file} ({result.reason}): "
        "no se puede conservar su ticket_prefix y el sync no escribira "
        "ticket_prefix: null por no poder leerlo; repara el fichero o pasa "
        "--prefix <PREFIJO>"
    )


def _read_existing_ticket_prefix(link_file: Path) -> str | None:
    """Return the ticket_prefix already declared in link_file, or None.

    Before: link_file may or may not exist; if it does, it may be unreadable.
    During: one tolerant read (UTF-8 BOM accepted) through ``read_motor_link``.
    After: the existing prefix string; None when the link is missing or declares no
           prefix. Raises ``MotorLinkUnreadableError`` (cause in the message) when
           the link exists but cannot be read: "unknown" is not "no prefix".
    """
    if link_file.is_symlink() and not link_file.exists():
        raise MotorLinkUnreadableError(
            f"{link_file} ilegible (io: symlink roto): ticket_prefix no recuperable"
        )
    result = _read_motor_link(link_file)
    if result.state == "UNREADABLE":
        raise MotorLinkUnreadableError(
            f"{link_file} ilegible ({result.reason}): ticket_prefix no recuperable"
        )
    if result.state != "OK":
        return None
    existing = result.data.get("ticket_prefix")
    if existing is not None and not isinstance(existing, str):
        raise MotorLinkUnreadableError(
            f"{link_file} ilegible (ticket_prefix no es string: "
            f"{type(existing).__name__}): ticket_prefix no recuperable"
        )
    return existing if isinstance(existing, str) and existing else None


def _read_motor_workspace_link(link_file: Path, *, tolerate_unreadable_link: bool):
    """Read a workspace link while applying only block-level tolerance.

    Before: ``link_file`` may be a missing, broken, readable, or unreadable
        motor-destination link.
    During: returns the parsed reader result and optionally treats only a
        block-unreadable link as absent.
    After: returns None for tolerated unreadability; field-level type errors
        remain visible to the caller that validates the payload.
    """
    if link_file.is_symlink() and not link_file.exists():
        if tolerate_unreadable_link:
            return None
        raise MotorLinkUnreadableError(
            f"{link_file} ilegible (io: symlink roto): "
            "motor_workspace_root no recuperable"
        )
    result = _read_motor_link(link_file)
    if result.state == "UNREADABLE":
        if tolerate_unreadable_link:
            return None
        raise MotorLinkUnreadableError(
            f"{link_file} ilegible ({result.reason}): "
            "motor_workspace_root no recuperable"
        )
    return result


def _read_existing_motor_workspace_root(
    link_file: Path, motor_root: Path, *, tolerate_unreadable_link: bool
) -> str | None:
    """Return a usable prior motor workspace root from a destination link.

    Before: ``link_file`` may be absent, malformed, or contain a stale path;
        ``motor_root`` identifies the motor currently writing the link.
    During: reads the prior link, optionally tolerates a block-unreadable link
        for an explicit prefix, validates its workspace directory and motor
        ownership, then performs a fail-open secondary ownership check on the
        workspace's own link when one exists. A non-string field always raises.
    After: returns the original string only when all required ownership and
        directory checks pass; returns None for stale or foreign values and
        raises ``MotorLinkUnreadableError`` for unreadable link data.
    """
    result = _read_motor_workspace_link(
        link_file, tolerate_unreadable_link=tolerate_unreadable_link
    )
    if result is None or result.state != "OK":
        return None

    existing = result.data.get("motor_workspace_root")
    if existing is not None and not isinstance(existing, str):
        raise MotorLinkUnreadableError(
            f"{link_file} ilegible (motor_workspace_root no es string: "
            f"{type(existing).__name__}): motor_workspace_root no recuperable"
        )
    if not isinstance(existing, str) or not existing:
        return None

    workspace = Path(existing)
    if not workspace.is_dir():
        return None
    stored_motor_root = result.data.get("motor_root")
    if not _same_motor_root(stored_motor_root, motor_root):
        return None

    if _workspace_link_conflicts_with_motor(workspace, motor_root):
        return None
    return existing


def _same_motor_root(stored_motor_root: object, motor_root: Path) -> bool:
    """Return whether a stored motor root identifies the current motor.

    Before: ``stored_motor_root`` may have any JSON type and either path may be
        missing or inaccessible.
    During: compares filesystem identity with ``os.path.samefile``.
    After: returns False for invalid or unverifiable values, never raising.
    """
    if not isinstance(stored_motor_root, str):
        return False
    try:
        return os.path.samefile(stored_motor_root, motor_root)
    except (OSError, TypeError):
        return False


def _workspace_link_conflicts_with_motor(workspace: Path, motor_root: Path) -> bool:
    """Check whether a readable secondary workspace link names another motor.

    Before: ``workspace`` is an existing prior workspace and its optional own
        motor link may be absent or malformed.
    During: reads the secondary link when present and compares its motor root.
    After: returns True only for an explicit, verifiable foreign motor; all
        missing or unreadable secondary evidence returns False.
    """
    workspace_link = workspace / ".agent" / "config" / "motor_destination_link.json"
    if not workspace_link.exists():
        return False
    try:
        workspace_payload = json.loads(workspace_link.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(workspace_payload, dict):
        return False
    workspace_motor_root = workspace_payload.get("motor_root")
    if not isinstance(workspace_motor_root, str):
        return False
    return not _same_motor_root(workspace_motor_root, motor_root)


def _resolve_motor_own_backup_workspace(motor_root: Path) -> str | None:
    """Resolve a motor's own link as a backup workspace source.

    Before: ``motor_root`` is the current motor checkout and its own link may
        be absent, malformed, stale, or incomplete.
    During: validates the link's motor identity and existing destination root.
    After: returns a valid ``destination_root`` string, or None without
        raising for any invalid or unreadable backup link.
    """
    own_link = motor_root / ".agent" / "config" / "motor_destination_link.json"
    try:
        if not own_link.is_file():
            return None
        payload = json.loads(own_link.read_text(encoding="utf-8-sig"))
        if not isinstance(payload, dict):
            return None
        stored_motor_root = payload.get("motor_root")
        if not _same_motor_root(stored_motor_root, motor_root):
            return None
        destination_root = payload.get("destination_root")
        if not isinstance(destination_root, str) or not Path(destination_root).is_dir():
            return None
        return destination_root
    except (OSError, TypeError, json.JSONDecodeError, UnicodeDecodeError):
        return None


def write_motor_destination_link(
    project_agent: Path,
    motor_root: Path,
    destination_root: Path,
    motor_version: str | None,
    destination_id: str | None = None,
    ticket_prefix: str | None = None,
    dry_run: bool = False,
    clear_ticket_prefix: bool = False,
    motor_sha: str | None = None,
) -> None:
    """
    Write the motor-destination link file in the destination workspace.

    Before: Destination .agent/config/ directory exists; link file may or may not exist.
    During: Creates/overwrites motor_destination_link.json with schema fields.
            ticket_prefix is PRESERVED from the existing link when no prefix is
            passed (WOT-2026-023i): a `--sync` without `--prefix` used to
            overwrite it with null, silently un-declaring the destination's
            namespace. That was survivable while prefix_resolver carried a
            hardcoded special case for WOT; now that WOT resolves through the
            links like any other prefix, a null-ed workspace link makes the
            topology guard fail to resolve WOT and block every motor ticket.
            Passing clear_ticket_prefix=True is the explicit way to null it.
    After: Link file exists with motor_root, motor_checkout, destination_root,
        motor_version, ticket_prefix, etc.

    Schema:
    - motor_root: absolute or derived path to the external motor
    - motor_checkout: resolved path to the motor's non-bare Git checkout
    - destination_root: absolute path to the destination workspace
    - motor_version: technical version from .agent/.version_manifest.json
    - motor_sha: motor HEAD commit sha at install/sync time (WOT-2026-024j).
      Used by destination_context.py as a live drift SIGNAL (never a gate):
      compares this pinned sha against the motor's current HEAD to warn how
      many commits stale the destination's motor reference is.
    - destination_id: stable identifier for the destination (optional, derived from path)
    - ticket_prefix: local ticket namespace prefix (e.g., 'XXX' for 'XXX-YYYY-NNN')
    - created_at: ISO-8601 UTC timestamp of install/sync
    - manifest_version: MANIFEST.workspace contract version applied

    Args:
        project_agent: Path to destination .agent/ directory.
        motor_root: Path to the motor central repository.
        destination_root: Path to the destination project root.
        motor_version: Version string from motor's .version_manifest.json.
        destination_id: Optional stable identifier; defaults to destination_root name.
        ticket_prefix: Optional ticket prefix for destination namespace (e.g., 'XXX').
            When None, an existing prefix in the link is preserved rather than nulled.
        dry_run: If True, simulate without writing.
        clear_ticket_prefix: Explicitly null the prefix instead of preserving it.
        motor_sha: Optional motor HEAD sha at write time (see get_motor_head_sha).
            Mirrors motor_version's "unknown" fallback when absent (additive,
            default None -- callers that don't pass it get "unknown", never a crash).
    """
    motor_checkout = _ensure_non_bare_motor_checkout(motor_root)
    config_dir = project_agent / "config"
    link_file = config_dir / "motor_destination_link.json"

    if destination_id is None:
        destination_id = destination_root.name

    preserve_existing_workspace = ticket_prefix is None and not clear_ticket_prefix
    if preserve_existing_workspace:
        ticket_prefix = _read_existing_ticket_prefix(link_file)

    declared_workspace = read_motor_workspace_root(motor_root)
    if declared_workspace is not None:
        motor_workspace_root = str(declared_workspace)
    else:
        motor_workspace_root = _read_existing_motor_workspace_root(
            link_file,
            motor_root,
            tolerate_unreadable_link=not preserve_existing_workspace,
        )
        if motor_workspace_root is None:
            motor_workspace_root = _resolve_motor_own_backup_workspace(motor_root)
            if motor_workspace_root is not None:
                print(
                    "[WARN] motor_workspace_root usa el respaldo del link propio del motor; "
                    "declara el workspace en .agent/config/motor_workspace.txt "
                    "para hacerlo explícito"
                )
        if motor_workspace_root is None:
            print(
                "[WARN] no se pudo resolver motor_workspace_root: crea "
                ".agent/config/motor_workspace.txt con el NOMBRE del workspace "
                "o usa el link propio del motor"
            )

    payload = {
        "motor_root": str(motor_root.resolve()),
        "motor_checkout": str(motor_checkout),
        "destination_root": str(destination_root.resolve()),
        "motor_version": motor_version or "unknown",
        "motor_sha": motor_sha or "unknown",
        "destination_id": destination_id,
        "ticket_prefix": ticket_prefix,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "manifest_version": MANIFEST_WORKSPACE_VERSION,
        # WOT-2026-053h: ruta del workspace de dogfooding del MOTOR, para que un
        # destino que escala (`prompts/escalate_to_motor.md`) sepa DONDE aterriza
        # su sobre sin adivinar. ADITIVO y puede ser None: un motor que no lo
        # declara deja el campo a null y el emisor cae a su fallback declarado --
        # nunca fabrica la ruta. Ver `read_motor_workspace_root`.
        "motor_workspace_root": motor_workspace_root,
    }

    if dry_run:
        print(f"[DRY-RUN] Would write motor-destination link: {link_file}")
        print(f"[DRY-RUN] Link payload: {json.dumps(payload, indent=2)}")
        return

    _require_no_link_at(
        project_agent,
        link_file,
        rel=Path("config/motor_destination_link.json"),
    )
    config_dir.mkdir(parents=True, exist_ok=True)
    link_file.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    print(f"[INFO] Wrote motor-destination link: {link_file}")


def _detect_host_setup(destination: Path) -> Path | None:
    """
    Return the first existing host-setup.{sh,ps1} in destination/.agent/, or None.

    Before: destination/.agent/ directory exists (post-copy).
    During: Scans for host-setup.sh first, then host-setup.ps1.
    After: Returns Path to hook if found, None otherwise.
    """
    agent_dir = destination / ".agent"
    for name in HOST_SETUP_CANDIDATES:
        candidate = agent_dir / name
        if candidate.exists() and candidate.is_file():
            return candidate
    return None


def _maybe_invoke_host_setup(
    destination: Path,
    *,
    auto_yes: bool = False,
    dry_run: bool = False,
    input_fn=input,
) -> int:
    """
    Detect and optionally invoke .agent/host-setup.{sh,ps1} in destination.

    Before: destination/.agent/ exists post-copy; hook may or may not be present.
    During:
      - Detects hook via _detect_host_setup().
      - If dry_run: prints "Would invoke" message, returns 0.
      - If found: prints first 20 lines, prompts for confirmation (unless auto_yes).
      - If confirmed: executes hook with cwd=destination.
    After:
      - Returns 0 if no hook, user declined, or success.
      - Returns non-zero exit code if hook failed (propagates, does not mask).

    Args:
        destination: Project root directory.
        auto_yes: Skip interactive confirmation (for CI).
        dry_run: Print what would happen without executing.
        input_fn: Injected input function for testing (default: built-in input).

    Returns:
        Exit code: 0 = no hook/skipped/success, non-zero = hook failed.
    """
    hook = _detect_host_setup(destination)
    if hook is None:
        return 0
    rel = hook.relative_to(destination)
    if dry_run:
        print(f"[DRY-RUN] Would invoke host setup hook: {rel}")
        return 0
    print(f"[host-setup] Detected: {rel}")
    print("[host-setup] First 20 lines:")
    for line in hook.read_text(encoding="utf-8").splitlines()[:20]:
        print(f"  {line}")
    if not auto_yes:
        answer = input_fn("[host-setup] Execute this script? (y/N) ").strip().lower()
        if answer != "y":
            print("[host-setup] Skipped by user.")
            return 0
    if hook.suffix == ".sh":
        cmd = ["bash", str(hook)]
    else:
        cmd = ["powershell", "-ExecutionPolicy", "Bypass", "-File", str(hook)]
    rc = subprocess.run(cmd, cwd=destination).returncode  # noqa: S603
    if rc != 0:
        print(f"[host-setup] FAILED with exit code {rc}", file=sys.stderr)
    return rc


def _write_prefix_to_project_md(
    destination_root: Path, prefix: str, dry_run: bool
) -> None:
    """
    Write or update 'Ticket prefix: XXX' in destination PROJECT.md.

    Before: destination_root/PROJECT.md may or may not exist; prefix is a non-empty string.
    During: Reads PROJECT.md, adds or updates 'Ticket prefix:' line.
    After: PROJECT.md contains 'Ticket prefix: {prefix}' near the top.

    Args:
        destination_root: Project root directory.
        prefix: Ticket prefix string (e.g., 'XXX').
        dry_run: If True, simulate without writing.
    """
    project_md = destination_root / "PROJECT.md"
    if not project_md.exists():
        # File should have been created by copy_project_template() — skip silently.
        if dry_run:
            print(
                f"[DRY-RUN] Would update {project_md} with ticket prefix"
                f" (file does not exist yet)"
            )
        return

    if dry_run:
        print(f"[DRY-RUN] Would update {project_md} with ticket prefix")
        return
    _require_no_link_at(destination_root, project_md, rel=Path("PROJECT.md"))
    content = project_md.read_text(encoding="utf-8")
    lines = content.splitlines()

    # Check if 'Ticket prefix:' already exists
    prefix_line_found = False
    new_lines = []
    for line in lines:
        if line.strip().startswith("Ticket prefix:"):
            prefix_line_found = True
            new_lines.append(f"Ticket prefix: {prefix}")
        else:
            new_lines.append(line)

    if not prefix_line_found:
        # Insert after first line (header)
        new_lines.insert(1, f"Ticket prefix: {prefix}")

    new_content = "\n".join(new_lines) + "\n"
    project_md.write_text(new_content, encoding="utf-8")
    print(f"[INFO] Updated {project_md} with ticket prefix")


# ---------------------------------------------------------------------------
# Memory rules sync (Fase 2 — WP-2026-179)
# ---------------------------------------------------------------------------


def parse_wing_sections(content: str) -> dict[str, str]:
    """Parse memory_rules.md content into sections keyed by Wing name.

    Before: Receives full text of a memory_rules.md file (may be empty).
    During: Looks for ``## Wing: <name>`` H2 headers. If none found, treats
            the entire content as belonging to wing 'project' for
            retrocompatibility with legacy files without Wing headers.
    After: Returns dict mapping lowercase wing name -> section text
           (including its ``## Wing:`` header).
    """
    if not content.strip():
        return {}

    wing_re = re.compile(r"^## Wing:\s*(.+)$", re.MULTILINE)
    matches = list(wing_re.finditer(content))

    if not matches:
        # Retrocompat: no Wing headers → assume all content is 'project'
        return {"project": content}

    sections: dict[str, str] = {}
    for i, match in enumerate(matches):
        wing = match.group(1).strip().lower()
        start = match.start()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(content)
        sections[wing] = content[start:end].rstrip()

    return sections


def merge_memory_rules(source_content: str, dest_content: str) -> str:
    """Merge portable wings (engine/meta) from source into dest, preserving project.

    Before: source_content is the motor's memory_rules.md; dest_content is the
            destination's (may be empty or legacy).
    During: Extracts engine/meta from source and project from dest. Renders a
            new file with canonical wing order: engine -> meta -> project.
            Idempotent: applying twice produces the same output.
    After: Returns merged markdown string ready to write to disk.
    """
    source_sections = parse_wing_sections(source_content)
    dest_sections = parse_wing_sections(dest_content)

    merged: dict[str, str] = {}
    for wing in ("engine", "meta"):
        if wing in source_sections:
            merged[wing] = source_sections[wing]

    if "project" in dest_sections:
        merged["project"] = dest_sections["project"]

    if not merged:
        return dest_content

    parts = [merged[w] for w in ("engine", "meta", "project") if w in merged]
    return "\n\n".join(parts) + "\n"


def sync_memory_rules(
    template_agent: Path,
    project_agent: Path,
    dry_run: bool = False,
) -> None:
    """Sync portable memory rules (engine/meta wings) from motor to destination.

    Before: template_agent and project_agent are valid ``.agent/`` directories.
    During: Reads motor's runtime/memory/memory_rules.md, extracts engine/meta
            wings, merges with destination's memory_rules.md preserving its
            project wing. Does NOT touch observations.jsonl or memory_profile.md.
    After: destination's memory_rules.md contains updated engine/meta rules
           alongside its original project rules.
    """
    source_rules = template_agent / "runtime" / "memory" / "memory_rules.md"
    dest_rules = project_agent / "runtime" / "memory" / "memory_rules.md"

    if not source_rules.exists():
        print("[INFO] Motor has no memory_rules.md — skipping memory sync.")
        return

    source_content = source_rules.read_text(encoding="utf-8")
    dest_content = dest_rules.read_text(encoding="utf-8") if dest_rules.exists() else ""

    merged = merge_memory_rules(source_content, dest_content)

    if dry_run:
        print(
            f"[DRY-RUN] Would sync memory_rules.md (engine/meta wings): "
            f"{source_rules} -> {dest_rules}"
        )
        return

    _rel_mem = Path("runtime/memory/memory_rules.md")
    _require_no_link_at(project_agent, dest_rules, rel=_rel_mem)
    dest_rules.parent.mkdir(parents=True, exist_ok=True)
    dest_rules.write_text(merged, encoding="utf-8")
    print(f"[INFO] Synced portable memory rules to {dest_rules}")


def copy_repomix_config(
    template_root: Path,
    destination_root: Path,
    dry_run: bool = False,
) -> bool:
    """
    Copy repomix.config.json template to destination workspace root.

    Before: template_root/agent_system/templates/repomix.config.json exists;
            destination_root is a valid path.
    During: Copies the template to destination_root/repomix.config.json.
            If template is missing, logs a warning and returns False.
    After: destination_root/repomix.config.json exists if template was found.

    Args:
        template_root: Path to the motor central repository root.
        destination_root: Path to the destination project root.
        dry_run: If True, simulate without writing.

    Returns:
        True if copied successfully (or dry-run), False if template missing.
    """
    source = template_root / "agent_system" / "templates" / "repomix.config.json"
    dest = destination_root / "repomix.config.json"

    if not source.exists():
        print(f"[WARN] repomix.config.json template not found at {source}")
        return False

    if dry_run:
        print(f"[DRY-RUN] Would copy repomix.config.json to {dest}")
        return True

    _require_no_link_at(destination_root, dest, rel=Path("repomix.config.json"))
    shutil.copy2(source, dest)
    print(f"[INFO] Copied repomix.config.json to {dest}")
    return True


def _warn_gitleaks_seed_divergence(seed: Path, target: Path) -> None:
    """WARN -- never clobber -- when a destino is missing seed allowlist sections.

    Before: seed and target exist; the destino OWNS its .gitleaks.toml (the
        no-clobber rule deliberately preserves its local customizations).
    During: imports the detection guard (WOT-2026-039k) lazily and compares the
        ``[[allowlists]]`` sections by EXACT value; it never edits the target.
    After: prints one WARN naming the absent seed sections, or stays silent when
        the destino already carries them all. A guard that cannot be imported
        must NEVER break an install, so the import is best-effort.
    """
    try:
        if str(TEMPLATE_ROOT) not in sys.path:
            sys.path.insert(0, str(TEMPLATE_ROOT))
        from scripts.check_gitleaks_seed_divergence import warn_on_seed_divergence
    except Exception:  # pragma: no cover - portability: never break an install
        return
    warn_on_seed_divergence(seed, target)


def copy_gitleaks_config(
    template_root: Path,
    destination_root: Path,
    dry_run: bool = False,
) -> bool:
    """
    Copy the portable gitleaks seed to destination_root/.gitleaks.toml (no-clobber).

    Before: template_root/agent_system/templates/gitleaks.config.toml may exist;
            destination_root is a valid path.
    During: If destination_root/.gitleaks.toml already exists, skips (no-clobber)
            to preserve a destino-customized config. Otherwise copies the seed.
            If the template is missing, logs a warning and returns False.
    After: destination_root/.gitleaks.toml exists (seed or pre-existing custom),
           unless the template was missing.

    Args:
        template_root: Path to the motor central repository root.
        destination_root: Path to the destination project root.
        dry_run: If True, simulate without writing.

    Returns:
        True if copied or skipped via no-clobber (or dry-run); False if template missing.
    """
    source = template_root / "agent_system" / "templates" / "gitleaks.config.toml"
    dest = destination_root / ".gitleaks.toml"

    if not source.exists():
        print(f"[WARN] gitleaks seed template not found at {source}")
        return False

    if dest.exists():
        print(f"[SKIP] .gitleaks.toml ya existe (no-clobber): {dest}")
        # WOT-2026-039k: the no-clobber opened a cascade gap -- seed additions
        # never reached an already-provisioned destino. Detect and NAME the
        # divergence (never auto-merge: the local section is preserved).
        _warn_gitleaks_seed_divergence(source, dest)
        return True

    if dry_run:
        print(f"[DRY-RUN] Would copy .gitleaks.toml seed to {dest}")
        return True

    _require_no_link_at(destination_root, dest, rel=Path(".gitleaks.toml"))
    shutil.copy2(source, dest)
    print(f"[INFO] Copied .gitleaks.toml seed to {dest}")
    return True


def _canonical_write_guard_command() -> str:
    """The exact PreToolUse command that gates Write|Edit|MultiEdit.

    Imports the trusted entrypoint module (same pattern as
    ``check_claude_settings_portability.py``) instead of duplicating its
    literal bootstrap string here -- a second hand-copied literal would drift
    from the canonical one the first time either is edited.
    """
    agent_hooks_dir = str(Path(__file__).resolve().parent.parent / ".agent" / "hooks")
    if agent_hooks_dir not in sys.path:
        sys.path.insert(0, agent_hooks_dir)
    import claude_guard_entry

    return claude_guard_entry.canonical_hook_command()


def propagate_claude_guard_hook(
    destination_root: Path,
    dry_run: bool = False,
) -> bool:
    """Merge the canonical PreToolUse write-guard hook into the destino's
    tracked ``.claude/settings.json`` (WOT-2026-071d).

    Before: destination_root/.claude/settings.json may be absent, present
        with unrelated hooks, or already carry the canonical guard (re-sync).
    During: a STRUCTURAL merge, never a clobber -- every top-level key and
        every hook list the destino already has is preserved; a
        Write|Edit|MultiEdit PreToolUse entry whose command does not already
        equal the canonical one is REPLACED (idempotent: re-running this on
        an already-wired destino is a no-op), and if no such entry exists one
        is appended. Written atomically (write-tmp + os.replace), the same
        pattern as write_motor_destination_link, so a crash mid-write never
        leaves a corrupt or half-written settings.json.
    After: destination_root/.claude/settings.json exists and its
        Write|Edit|MultiEdit PreToolUse hook is exactly
        claude_guard_entry.canonical_hook_command(). Returns True on success
        (or dry-run); False only if an existing settings.json could not be
        parsed as JSON (fail-safe: never overwrites a file it cannot read).
    """
    import os
    import tempfile

    settings_path = destination_root / ".claude" / "settings.json"
    canonical_command = _canonical_write_guard_command()

    existing: dict = {}
    if settings_path.exists():
        try:
            existing = json.loads(settings_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            print(f"[ERROR] {settings_path} is not valid JSON: {exc}")
            return False

    hooks = existing.setdefault("hooks", {})
    pretooluse = hooks.setdefault("PreToolUse", [])
    canonical_hook = {"type": "command", "command": canonical_command}

    gating_entries = [
        entry
        for entry in pretooluse
        if all(
            tok in entry.get("matcher", "") for tok in ("Write", "Edit", "MultiEdit")
        )
    ]
    already_wired = any(
        canonical_hook in entry.get("hooks", []) for entry in gating_entries
    )

    if already_wired:
        action = "already-wired"
    elif gating_entries:
        # At least one gating entry exists but none carries the canonical
        # command: fix every one of them in place (never silently leave a
        # stale/duplicate write-guard entry alongside the canonical one).
        for entry in gating_entries:
            entry["hooks"] = [canonical_hook] + [
                h for h in entry.get("hooks", []) if h != canonical_hook
            ]
        action = "updated"
    else:
        pretooluse.append(
            {"matcher": "Write|Edit|MultiEdit", "hooks": [canonical_hook]}
        )
        action = "added"

    if dry_run:
        print(
            f"[DRY-RUN] Would {action} guard_paths PreToolUse hook in {settings_path}"
        )
        return True

    if action == "already-wired":
        print(f"[SKIP] guard_paths PreToolUse hook already wired in {settings_path}")
        return True

    settings_path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(
        dir=str(settings_path.parent),
        prefix="settings_",
        suffix=".json.tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(existing, indent=2, ensure_ascii=False) + "\n")
        os.replace(temp_path, str(settings_path))
    except Exception:
        import contextlib

        with contextlib.suppress(OSError):
            os.unlink(temp_path)
        raise

    print(
        f"[INFO] {action.capitalize()} guard_paths PreToolUse hook in {settings_path}"
    )
    return True


def _canonical_session_start_command() -> str:
    """The exact SessionStart command that invokes session_start_hook.py.

    WOT-2026-058a: this is the dedicated fail-OPEN generator
    (``canonical_session_start_command``), NOT the generic
    ``canonical_command_for`` -- a user decision made SessionStart's
    launcher degrade gracefully (warning additionalContext, exit 0) rather
    than refuse to open the session when session_start_hook.py cannot be
    resolved in a destino. Every other hook this installer propagates
    (the write guard) stays fail-closed, unchanged.
    """
    agent_hooks_dir = str(Path(__file__).resolve().parent.parent / ".agent" / "hooks")
    if agent_hooks_dir not in sys.path:
        sys.path.insert(0, agent_hooks_dir)
    import claude_guard_entry

    return claude_guard_entry.canonical_session_start_command()


def propagate_session_start_hook(
    destination_root: Path,
    dry_run: bool = False,
) -> bool:
    """Merge the canonical SessionStart hook into the destino's tracked
    ``.claude/settings.json`` (sibling of ``propagate_claude_guard_hook``,
    same structural-merge/atomic-write/idempotent contract -- only the hook
    kind differs: ``SessionStart`` with an empty matcher, not ``PreToolUse``
    gating Write|Edit|MultiEdit).

    Before: destination_root/.claude/settings.json may be absent, present
        with unrelated hooks, or already carry the canonical SessionStart
        entry (re-sync).
    During: a STRUCTURAL merge, never a clobber -- every top-level key and
        every hook list the destino already has is preserved; a
        ``SessionStart`` entry whose command does not already equal the
        canonical one is REPLACED (idempotent), and if no such entry exists
        one is appended. Written atomically (write-tmp + os.replace), same
        pattern as ``propagate_claude_guard_hook``.
    After: destination_root/.claude/settings.json exists and its
        ``SessionStart`` hook is exactly
        ``claude_guard_entry.canonical_session_start_command()`` (fail-OPEN,
        WOT-2026-058a).
        Returns True on success (or dry-run); False only if an existing
        settings.json could not be parsed as JSON (fail-safe: never
        overwrites a file it cannot read).
    """
    import os
    import tempfile

    settings_path = destination_root / ".claude" / "settings.json"
    canonical_command = _canonical_session_start_command()

    existing: dict = {}
    if settings_path.exists():
        try:
            existing = json.loads(settings_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            print(f"[ERROR] {settings_path} is not valid JSON: {exc}")
            return False

    hooks = existing.setdefault("hooks", {})
    session_start = hooks.setdefault("SessionStart", [])
    canonical_hook = {"type": "command", "command": canonical_command}

    # SessionStart has no matcher to disambiguate entries by (unlike the
    # PreToolUse write guard, which keys on Write|Edit|MultiEdit): any entry
    # already present is treated as THE gating entry for this hook kind.
    #
    # WOT-2026-058a Revisor finding (codex, ronda 2, P1): checking only
    # whether canonical_hook is PRESENT (``in``) let a stale literal
    # survive FOREVER once BOTH the new and an old command coexisted in
    # the same entry -- a real reachable state for any destino that was
    # already re-synced once by the prior (pre-fix) prepend-and-keep
    # logic. already_wired must require EVERY entry to contain EXACTLY
    # [canonical_hook], never merely CONTAIN it.
    already_wired = bool(session_start) and all(
        entry.get("hooks") == [canonical_hook] for entry in session_start
    )

    if already_wired:
        action = "already-wired"
    elif session_start:
        # WOT-2026-058a: REPLACE (not prepend-and-keep) every existing
        # entry's hooks with exactly [canonical_hook]. A destino installed
        # before this ticket carries the OLD fail-closed command here; the
        # old prepend-and-filter-only-the-new-literal logic left that stale
        # hook sitting right alongside the new fail-open one, so a missing
        # target still ran the stale rc=2 launcher on re-sync (Revisor P1,
        # codex, caught by behavioral review -- the existing tests only
        # asserted hooks[0], never the list's full length).
        for entry in session_start:
            entry["hooks"] = [canonical_hook]
        action = "updated"
    else:
        session_start.append({"matcher": "", "hooks": [canonical_hook]})
        action = "added"

    if dry_run:
        print(f"[DRY-RUN] Would {action} SessionStart hook in {settings_path}")
        return True

    if action == "already-wired":
        print(f"[SKIP] SessionStart hook already wired in {settings_path}")
        return True

    settings_path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(
        dir=str(settings_path.parent),
        prefix="settings_",
        suffix=".json.tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(existing, indent=2, ensure_ascii=False) + "\n")
        os.replace(temp_path, str(settings_path))
    except Exception:
        import contextlib

        with contextlib.suppress(OSError):
            os.unlink(temp_path)
        raise

    print(f"[INFO] {action.capitalize()} SessionStart hook in {settings_path}")
    return True


# Exact legacy literals historically written by this motor.  This is a closed
# migration list: a destination command is never classified by a substring.
def _pre_058a_session_start_command() -> str:
    """The exact fail-closed SessionStart literal installers wrote before 058a.

    Before: called once while the closed legacy migration list is built.
    During: asks the single-source generator for the FAIL-CLOSED bootstrap of
        ``session_start_hook.py`` -- the literal every destination installed
        before WOT-2026-058a carries on disk (058a switched SessionStart to the
        dedicated fail-OPEN launcher, so the current canonical literal differs).
    After: returns the literal. A change in the generator template would change
        it, so a focused test pins the historic text.
    """
    agent_hooks_dir = str(Path(__file__).resolve().parent.parent / ".agent" / "hooks")
    if agent_hooks_dir not in sys.path:
        sys.path.insert(0, agent_hooks_dir)
    import claude_guard_entry

    return claude_guard_entry.canonical_command_for(
        "session_start_hook.py", "agent_hooks"
    )


_LEGACY_MOTOR_HOOK_COMMANDS: dict[tuple[str, str], frozenset[str]] = {
    ("PreToolUse", "Write|Edit|MultiEdit"): frozenset(
        {"python .agent/hooks/guard_paths.py"}
    ),
    ("PreCompact", ""): frozenset({"python .agent/hooks/pre_compact_hook.py"}),
    ("PostToolUse", "Read|Grep|Glob|WebFetch"): frozenset(
        {"python .agent/hooks/native_post_tool_hook.py"}
    ),
    ("PostToolUse", "Write|Edit|MultiEdit"): frozenset(
        {"python scripts/encoding_post_write_hook.py"}
    ),
    ("Stop", ""): frozenset({"python .agent/hooks/native_stop_hook.py"}),
    ("SubagentStop", ""): frozenset({"python .agent/hooks/subagent_stop_hook.py"}),
    ("SessionStart", ""): frozenset(
        {
            "python .agent/hooks/session_start_hook.py",
            _pre_058a_session_start_command(),
        }
    ),
}


def _managed_hook_commands() -> dict[tuple[str, str], str]:
    """Return the gate-owned canonical commands without duplicating literals.

    Before: no arguments; the motor's ``.agent/hooks`` package is importable
        from this checkout (the function makes it importable if needed).
    During: imports ``claude_guard_entry`` -- the single source of every hook
        literal -- and asks it for each managed ``(event, matcher)`` command.
        ``SessionStart`` routes to the dedicated fail-OPEN generator; every
        other event uses the fail-CLOSED ``canonical_command_for``.
    After: returns a new dict keyed by ``(event, matcher)``. No I/O beyond the
        one-time module import; callers must treat the result as read-only.
    """
    agent_hooks_dir = str(Path(__file__).resolve().parent.parent / ".agent" / "hooks")
    if agent_hooks_dir not in sys.path:
        sys.path.insert(0, agent_hooks_dir)
    import claude_guard_entry

    return {
        (
            "PreToolUse",
            "Write|Edit|MultiEdit",
        ): claude_guard_entry.canonical_hook_command(),
        ("PreCompact", ""): claude_guard_entry.canonical_command_for(
            "pre_compact_hook.py", "agent_hooks"
        ),
        (
            "PostToolUse",
            "Read|Grep|Glob|WebFetch",
        ): claude_guard_entry.canonical_command_for(
            "native_post_tool_hook.py", "agent_hooks"
        ),
        (
            "PostToolUse",
            "Write|Edit|MultiEdit",
        ): claude_guard_entry.canonical_command_for(
            "encoding_post_write_hook.py", "scripts"
        ),
        ("Stop", ""): claude_guard_entry.canonical_command_for(
            "native_stop_hook.py", "agent_hooks"
        ),
        ("SubagentStop", ""): claude_guard_entry.canonical_command_for(
            "subagent_stop_hook.py", "agent_hooks"
        ),
        ("SessionStart", ""): claude_guard_entry.canonical_session_start_command(),
    }


def _team_hook_commands(destination_root: Path) -> dict[tuple[str, str], str]:
    """Return the two extra commands of a destination with its own flight team.

    Before: the destination may have a motor link; the list lives in the flight workspace.
    During: ask the guard itself who has a team, so the list has a single reader here.
    After: return the model guard for every dispatch tool and the environment-dump guard for
        Bash, or an empty dict; a list that cannot be trusted raises ``ValueError``.
    """
    agent_hooks_dir = str(Path(__file__).resolve().parent.parent / ".agent" / "hooks")
    if agent_hooks_dir not in sys.path:
        sys.path.insert(0, agent_hooks_dir)
    import claude_guard_entry
    import guard_model_level

    if guard_model_level.destino_con_equipo(destination_root) is None:
        return {}
    scripts = dict.fromkeys(
        sorted(guard_model_level.EXPECTED_MATCHERS), "guard_model_level.py"
    )
    scripts["Bash"] = "guard_bash_env_dump.py"
    return {
        ("PreToolUse", matcher): claude_guard_entry.canonical_command_for(script)
        for matcher, script in scripts.items()
    }


def _render_for_log(value: object) -> str:
    """ASCII-safe, bounded rendering of a hook value for WARN lines.

    Before: ``value`` is a command (or the hook dict when it has no command).
    During: stringifies it and escapes non-ASCII (a lone surrogate would
        otherwise raise UnicodeEncodeError on a cp1252 console mid-sync).
    After: returns at most 160 characters of printable ASCII.
    """
    return str(value).encode("ascii", "backslashreplace").decode("ascii")[:160]


def _hook_command_problem(hook: dict) -> str | None:
    """Return why a ``type: command`` hook cannot be validated or written.

    Before: ``hook`` is a dict the caller already checked is an object.
    During: audits only ``type: command`` hooks -- the portability gate ignores
        every other hook type, so a P8 block there would break the invariant
        "gate-empty is never blocked"; the audited command must be a string
        that can be re-encoded as UTF-8.
    After: returns a short diagnostic, or ``None`` when the hook is acceptable.
        A lone surrogate is rejected here because ``json.dumps`` +
        ``write_text`` would otherwise raise mid-write and leave a ``.sync-tmp``.
    """
    if hook.get("type") != "command":
        return None
    command = hook.get("command")
    if not isinstance(command, str):
        return "command is not a string"
    try:
        command.encode("utf-8")
    except UnicodeEncodeError:
        return "command contains a lone surrogate and cannot be written as UTF-8"
    return None


def propagate_managed_claude_hooks(  # noqa: C901
    destination_root: Path, dry_run: bool = False
) -> bool:
    """Migrate only exact legacy motor hooks and add missing canonical hooks.

    Before: the destination settings may be absent or a JSON object.
    During: reads UTF-8 with BOM tolerance, replaces only commands enumerated in
    ``_LEGACY_MOTOR_HOOK_COMMANDS`` (including the pre-058a fail-closed
    SessionStart literal real destinations carry). Simple duplicate entries are
    consolidated; entries with destination metadata keep their own hooks in
    place. A single census pass warns about every owned hook that the gate will
    reject, once per entry. ``type: command`` hooks whose command is not a
    UTF-8-encodable string fail closed before any write.
    After: returns False without writing when the file is unreadable, invalid,
    or would leave a ``.sync-tmp`` behind; never raises mid-write.
    """
    settings_path = destination_root / ".claude" / "settings.json"
    existing: dict = {}
    if settings_path.exists():
        try:
            existing = json.loads(settings_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError, RecursionError) as exc:
            print(f"[ERROR] {settings_path} is not valid JSON: {exc}")
            return False
        if not isinstance(existing, dict):
            print(f"[ERROR] {settings_path} root is not a JSON object")
            return False
    hooks = existing.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        print(f"[ERROR] {settings_path} hooks is not a JSON object")
        return False
    for event, entries in hooks.items():
        if not isinstance(entries, list):
            print(f"[ERROR] {settings_path} hooks.{event} is not a list")
            return False
        for index, entry in enumerate(entries):
            if not isinstance(entry, dict):
                print(
                    f"[ERROR] {settings_path} hooks.{event}[{index}] is not an object"
                )
                return False
            if "matcher" in entry and not isinstance(entry["matcher"], str):
                print(
                    f"[ERROR] {settings_path} hooks.{event}[{index}].matcher is not a string"
                )
                return False
            hook_list = entry.get("hooks", [])
            if not isinstance(hook_list, list):
                print(
                    f"[ERROR] {settings_path} hooks.{event}[{index}].hooks is not a list"
                )
                return False
            for hook_index, hook in enumerate(hook_list):
                if not isinstance(hook, dict):
                    print(
                        f"[ERROR] {settings_path} hooks.{event}[{index}].hooks["
                        f"{hook_index}] is not an object"
                    )
                    return False
                problem = _hook_command_problem(hook)
                if problem is not None:
                    print(
                        f"[ERROR] {settings_path} hooks.{event}[{index}].hooks["
                        f"{hook_index}] {problem}"
                    )
                    return False
    # Exact document snapshot: ``changed`` is derived from it at the end, so the
    # SKIP branch is reachable (an unconditional ``changed = True`` made it dead)
    # and a rewrite never happens when the resulting document is identical.
    original_document = json.dumps(existing, sort_keys=True, ensure_ascii=False)
    # Import the gate's actual matcher predicate.  The installer must migrate
    # exactly the entries the portability gate considers write-gating; a copied
    # token check would drift when the gate changes its definition.
    try:
        from scripts.check_claude_settings_portability import _gating_entries
    except ImportError:
        from check_claude_settings_portability import _gating_entries  # type: ignore

    try:
        team_commands = _team_hook_commands(destination_root)
    except ValueError as exc:
        print(f"[ERROR] team guards not installed in {destination_root}: {exc}")
        return False
    managed_commands = {**_managed_hook_commands(), **team_commands}
    managed_matchers_by_event: dict[str, set[str]] = {}
    for managed_event, managed_matcher in managed_commands:
        managed_matchers_by_event.setdefault(managed_event, set()).add(managed_matcher)
    # One census pass over the document: the same entry must be reported once,
    # not once per managed matcher of its event (PostToolUse has two). A
    # MANAGED command under a NON-managed matcher is reported too: the gate
    # rejects that matcher as an unknown target, so staying silent would be the
    # F1 symptom (sync green, gate red, mute).
    for census_event, census_entries in hooks.items():
        if census_event == "PreToolUse":
            # Gating alternates are reported by the consolidation branch below.
            continue
        census_matchers = managed_matchers_by_event.get(census_event)
        for entry in census_entries:
            if (
                census_matchers is not None
                and entry.get("matcher", "") in census_matchers
            ):
                continue
            own_hooks = entry.get("hooks", [])
            if not own_hooks:
                continue
            for own_hook in own_hooks:
                command = (
                    own_hook.get("command") if isinstance(own_hook, dict) else None
                )
                rendered = _render_for_log(command if command is not None else own_hook)
                print(
                    "[WARN] hook en evento no gestionado (censo): se conserva en "
                    "su entrada y el gate lo rechaza; "
                    f"destino={_render_for_log(destination_root)} "
                    f"evento={_render_for_log(census_event)} "
                    f"matcher={_render_for_log(entry.get('matcher', ''))} "
                    f"comando={rendered}"
                )
    for (event, matcher), canonical in managed_commands.items():
        entries = hooks.setdefault(event, [])
        if not isinstance(entries, list):
            print(f"[ERROR] {settings_path} hooks.{event} is not a list")
            return False
        candidates = (
            _gating_entries({"hooks": {event: entries}})
            if event == "PreToolUse" and (event, matcher) not in team_commands
            else [
                entry
                for entry in entries
                if isinstance(entry, dict) and entry.get("matcher", "") == matcher
            ]
        )
        groups: dict[str, list[dict]] = {}
        for entry in candidates:
            if not isinstance(entry, dict) or not isinstance(
                entry.get("hooks", []), list
            ):
                print(
                    f"[ERROR] {settings_path} managed hooks.{event} entry is malformed"
                )
                return False
            groups.setdefault(entry.get("matcher", ""), []).append(entry)
        if not groups:
            groups = {matcher: []}

        legacy = _LEGACY_MOTOR_HOOK_COMMANDS.get((event, matcher), frozenset())
        has_managed_matcher = matcher in groups
        for group_matcher, group in groups.items():
            if not group:
                entries.append(
                    {
                        "matcher": matcher,
                        "hooks": [{"type": "command", "command": canonical}],
                    }
                )
                continue
            managed = any(
                isinstance(hook, dict)
                and hook.get("type") == "command"
                and hook.get("command") in {*legacy, canonical}
                for entry in group
                for hook in entry.get("hooks", [])
            )
            if not managed and group_matcher != matcher:
                for entry in group:
                    for own_hook in entry.get("hooks", []):
                        command = own_hook.get("command")
                        rendered = _render_for_log(
                            command if command is not None else own_hook
                        )
                        print(
                            "[WARN] hook propio en matcher gating alternativo: "
                            "se conserva en su entrada; se anade el comando canonico "
                            "en una entrada propia, pero el gate seguira rojo "
                            "mientras este hook propio permanezca en un matcher "
                            "gating; "
                            f"destino={_render_for_log(destination_root)} "
                            f"evento={_render_for_log(event)} "
                            f"matcher={_render_for_log(entry.get('matcher', ''))} "
                            f"comando={rendered}"
                        )
                continue

            first = group[0]
            own_hooks: list[tuple[dict, dict]] = []
            retained_group: list[dict] = []
            for entry in group:
                retained: list[dict] = []
                for hook in entry.get("hooks", []):
                    exact_managed = (
                        isinstance(hook, dict)
                        and hook.get("type") == "command"
                        and hook.get("command") in {*legacy, canonical}
                    )
                    if not exact_managed:
                        retained.append(hook)
                        own_hooks.append((entry, hook))
                simple_entry = set(entry) <= {
                    "matcher",
                    "hooks",
                }
                if entry is first or simple_entry:
                    entry["hooks"] = retained
                    retained_group.extend(retained)
                else:
                    # Destination metadata makes this an owned entry. Remove
                    # only exact motor commands; keep its own hooks in place.
                    entry["hooks"] = retained
                if entry is not first and simple_entry:
                    entries[:] = [
                        candidate for candidate in entries if candidate is not entry
                    ]
            first["hooks"] = [
                {"type": "command", "command": canonical},
                *retained_group,
            ]
            for owner_entry, own_hook in own_hooks:
                command = (
                    own_hook.get("command") if isinstance(own_hook, dict) else None
                )
                rendered = _render_for_log(command if command is not None else own_hook)
                print(
                    "[WARN] hook propio en entrada gating: "
                    "check_claude_settings_portability seguira dando rc 1 hasta "
                    "que el dueno del destino lo mueva; el comando se conserva "
                    "(se consolida solo desde entradas simples); "
                    f"destino={_render_for_log(destination_root)} "
                    f"evento={_render_for_log(event)} "
                    f"matcher={_render_for_log(owner_entry.get('matcher', ''))} "
                    f"comando={rendered}"
                )
        if not has_managed_matcher:
            entries.append(
                {
                    "matcher": matcher,
                    "hooks": [{"type": "command", "command": canonical}],
                }
            )
    changed = (
        json.dumps(existing, sort_keys=True, ensure_ascii=False) != original_document
    )
    if dry_run:
        print(
            f"[DRY-RUN] Would {'update' if changed else 'keep'} managed Claude hooks in {settings_path}"
        )
        return True
    if not changed:
        print(f"[SKIP] Managed Claude hooks already canonical in {settings_path}")
        return True
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = settings_path.with_name(settings_path.name + ".sync-tmp")
    try:
        temp_path.write_text(
            json.dumps(existing, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        os.replace(temp_path, settings_path)
    except (OSError, ValueError) as exc:
        # Never leave a .sync-tmp behind: UnicodeEncodeError (lone surrogate)
        # and circular-reference ValueErrors used to escape as bare OSError
        # did not cover them.
        temp_path.unlink(missing_ok=True)
        print(f"[ERROR] {settings_path} could not be written: {exc}")
        return False
    print(f"[INFO] Updated managed Claude hooks in {settings_path}")
    return True


def copy_project_template(
    template_root: Path,
    destination_root: Path,
    prefix: str | None = None,
    dry_run: bool = False,
) -> bool:
    """
    Copy PROJECT_TEMPLATE.md to destination as PROJECT.md (only if not exists).

    Before: template_root/agent_system/templates/PROJECT_TEMPLATE.md exists;
            destination_root is a valid path.
    During: Reads template, optionally substitutes ``Ticket prefix: XXX``
            placeholder with the provided prefix. Never overwrites an existing
            PROJECT.md at destination.
    After: destination_root/PROJECT.md exists with template content.

    Args:
        template_root: Path to the motor central repository root.
        destination_root: Path to the destination project root.
        prefix: Optional ticket prefix to substitute (replaces ``XXX``).
        dry_run: If True, simulate without writing.

    Returns:
        True if copied (or would copy), False if skipped (already exists
        or template missing).
    """
    source = template_root / "agent_system" / "templates" / "PROJECT_TEMPLATE.md"
    dest = destination_root / "PROJECT.md"

    if not source.exists():
        print(f"[WARN] PROJECT_TEMPLATE.md not found at {source}")
        return False

    if dest.exists():
        print(f"[SKIP] {dest} already exists — not overwriting")
        return False

    if dry_run:
        print(f"[DRY-RUN] Would copy PROJECT_TEMPLATE.md to {dest}")
        if prefix:
            print(f"[DRY-RUN] Would substitute Ticket prefix with: {prefix}")
        return True

    content = source.read_text(encoding="utf-8")
    if prefix:
        content = content.replace("Ticket prefix: XXX", f"Ticket prefix: {prefix}")

    _require_no_link_at(destination_root, dest, rel=Path("PROJECT.md"))
    dest.write_text(content, encoding="utf-8")
    print(f"[INFO] Created {dest} from PROJECT_TEMPLATE.md")
    if prefix:
        print(f"[INFO] Set Ticket prefix to: {prefix}")
    else:
        print(
            "[HINT] Edit PROJECT.md and replace 'Ticket prefix: XXX' with your actual prefix."
        )
    return True


def _glossary_state(template_root: Path, project_agent: Path) -> str:
    """Say what the destination's ``glossary.md`` is (WOT-2026-219g).

    Before: ``template_root`` is the motor root; the destination file may not exist.
    During: read-only. A directory, an unreadable file or a link that leads somewhere
            counts as the owner's. A dangling link counts as absent, as before: the
            plan lists it and the P4 preflight stops the sync (WOT-2026-148a).
    After: ``none`` (the motor ships no template), ``absent``, ``retired`` (an untouched
           copy of a glossary no longer shipped), ``current`` (it already points to the
           vocabulary) or ``own`` (the owner's text, without that pointer).
    """
    if not (template_root / "agent_system" / "templates" / "glossary.md").exists():
        return "none"
    dest = project_agent / "glossary.md"
    if not dest.exists():
        return "absent"
    try:
        content = dest.read_bytes().replace(b"\r\n", b"\n")
    except OSError:
        return "own"
    if VOCABULARY_RELPATH.encode() in content:
        return "current"
    untouched = hashlib.sha256(content).hexdigest() in RETIRED_GLOSSARY_SHA256
    return "retired" if untouched and not is_link_like(dest) else "own"


def glossary_needs_write(template_root: Path, project_agent: Path) -> bool:
    """True when ``copy_knowledge_docs`` would write ``glossary.md``.

    Before/During: see ``_glossary_state``; read-only.
    After: the write plan and the copy share this one answer.
    """
    return _glossary_state(template_root, project_agent) in ("absent", "retired")


def copy_knowledge_docs(
    template_root: Path, project_agent: Path, dry_run: bool = False
) -> None:
    """Copy glossary and microagents from motor to destination workspace."""
    # 1. Copy glossary.md
    source_glossary = template_root / "agent_system" / "templates" / "glossary.md"
    dest_glossary = project_agent / "glossary.md"

    state = _glossary_state(template_root, project_agent)
    if glossary_needs_write(template_root, project_agent):
        verb, done = (
            ("replace the retired", "Replaced the retired")
            if state == "retired"
            else ("copy", "Created")
        )
        if dry_run:
            print(f"[DRY-RUN] Would {verb} glossary.md to {dest_glossary}")
        else:
            # `_atomic_copy` sustituye un enlace colgante en vez de seguirlo.
            _atomic_copy(source_glossary, dest_glossary)
            print(f"[INFO] {done} {dest_glossary} from template")
    elif state == "own":
        print(
            f"[WARN] {dest_glossary} tiene texto propio y no se toca. Las palabras del "
            f"motor (CO, IM, TR...) estan en {(template_root / VOCABULARY_RELPATH).as_posix()}: "
            f"apuntalo en tu glosario, como hace {source_glossary.as_posix()}"
        )

    # 2. Copy microagents
    source_microagents = template_root / "agent_system" / "templates" / "microagents"
    dest_microagents = project_agent / "microagents"

    if source_microagents.exists():
        for doc in source_microagents.glob("*.md"):
            dest_doc = dest_microagents / doc.name
            if not dest_doc.exists():
                if dry_run:
                    print(f"[DRY-RUN] Would copy microagent {doc.name} to {dest_doc}")
                else:
                    _require_no_link_in_chain(
                        project_agent, Path("microagents") / doc.name
                    )
                    _atomic_copy(doc, dest_doc)
                    print(f"[INFO] Created {dest_doc} from template")


def copy_destination_bootstrap(
    project_agent: Path,
    dry_run: bool = False,
) -> None:
    """Provision destination context directory and config for bootstrap.

    Creates .agent/context/ and deposits destination_context.json with default
    configuration (only if not exists — never overwrites local customizations).

    Before: project_agent (.agent/ dir) exists.
    During: Creates .agent/context/ directory if absent. Writes
            destination_context.json with default max_bytes if the file does not
            already exist at .agent/config/destination_context.json.
    After: .agent/context/ exists; destination_context.json exists or existed.
           Idempotent: second call is no-op.
    """
    # 1. Ensure context directory exists
    context_dir = project_agent / "context"
    if dry_run:
        if not context_dir.exists():
            print(f"[DRY-RUN] Would create context directory: {context_dir}")
    else:
        context_dir.mkdir(parents=True, exist_ok=True)
        print(f"[INFO] Ensured context directory: {context_dir}")

    # 1b. Ensure system-health audits directory (always, before any early return)
    _ensure_system_health_audits_dir(project_agent, dry_run=dry_run)

    # 2. Deposit destination_context.json only if not exists
    _rel_config_ctx = Path("config/destination_context.json")
    config_file = project_agent / _rel_config_ctx
    if config_file.exists():
        print(f"[SKIP] {config_file} already exists — not overwriting")
        return

    if dry_run:
        print(f"[DRY-RUN] Would create default {config_file}")
        return

    _require_no_link_at(project_agent, config_file, rel=_rel_config_ctx)
    payload = {
        "version": "1",
        "max_bytes": 204800,
        "created_by": "install_agent_system.py",
    }
    config_file.parent.mkdir(parents=True, exist_ok=True)
    config_file.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    print(f"[INFO] Created default {config_file}")


def _ensure_system_health_audits_dir(
    project_agent: Path, dry_run: bool = False
) -> None:
    """Ensure the destination keeps periodic system-health audits (never overwrite).

    Before: project_agent (.agent/ dir) exists.
    During: Creates .agent/audits/system_health/ if absent. The motor executes the
            audit (collect_system_health.py); the destination conserves the
            evidence here. Existing audit folders are never touched.
    After: .agent/audits/system_health/ exists. Idempotent: second call is no-op.
    """
    audits_dir = project_agent / "audits" / "system_health"
    if audits_dir.exists():
        return
    if dry_run:
        print(f"[DRY-RUN] Would create audits directory: {audits_dir}")
        return
    _require_no_link_in_chain(project_agent, Path("audits/system_health"))
    audits_dir.mkdir(parents=True, exist_ok=True)
    print(f"[INFO] Ensured system-health audits directory: {audits_dir}")


@dataclass
class SyncPlan:
    """What a sync will do, computed read-only BEFORE the first write (WOT-2026-140a).

    ``entries`` are ``(action, rel, reason)`` with action in COPY / UPDATE / SAME /
    PROTECT / PRUNE / FLIP / NOTE and ``rel`` relative to ``.agent/``; ``warnings`` are the
    ready-to-print [WARN]/[HINT] lines; ``safe_residues`` are the residues the real
    run will prune (git-tracked ones already removed).
    """

    entries: list[tuple[str, str, str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    safe_residues: list[Path] = field(default_factory=list)


def _short_names(names: Iterable[str], cap: int = _PLAN_NAME_CAP) -> str:
    """Format names for a one-line warning.

    Before: ``names`` is any iterable of strings.
    During: sorts them and keeps at most ``cap``.
    After: comma-joined, with ``(+N)`` for the omitted remainder; ``-`` when empty.
    """
    items = sorted(names)
    if not items:
        return "-"
    shown = ",".join(items[:cap])
    return shown + (f" (+{len(items) - cap})" if len(items) > cap else "")


def _load_json_object(path: Path) -> tuple[dict | None, str | None]:
    """Read ``path`` as a JSON object without raising.

    Before: ``path`` may be missing, unreadable or malformed.
    During: one read plus ``json.loads``.
    After: ``(dict, None)`` on success, ``(None, reason)`` otherwise (unreadable, not
           JSON, or a root that is not an object).
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return None, str(exc)
    if not isinstance(data, dict):
        return None, "la raiz no es un objeto JSON"
    return data, None


def _agents_divergence_lines(
    src: Path, dst: Path, motor_root: Path, dest_root: Path
) -> list[str]:
    """Report how a protected ``agents.json`` differs from the motor's, without merging.

    Before: ``dst`` exists and was protected (no-clobber); ``src`` is the motor's file.
    During: read-only. Compares top-level keys, ignoring ``active_profile`` (the
            installer flips it), ``_migrations`` and ``_note``.
    After: ``[]`` when nothing beyond those keys differs; else one fixed-format [WARN]
           line (sorted names, at most 8 each) plus the [HINT] with the adoption command.
           An unreadable destination file yields a single [WARN] and stays protected.
    """
    dst_data, err = _load_json_object(dst)
    if dst_data is None:
        return [f"[WARN] config/agents.json: PROTEGIDO pero ilegible como JSON: {err}"]
    src_data, _ = _load_json_object(src)
    if src_data is None:
        return []
    ignored = _AGENTS_DIVERGENCE_IGNORED_KEYS
    keys_dst, keys_src = set(dst_data) - ignored, set(src_data) - ignored
    only_motor, only_dest = keys_src - keys_dst, keys_dst - keys_src
    differing = {k for k in keys_src & keys_dst if src_data[k] != dst_data[k]}
    sv_dst = dst_data.get("schema_version", "?")
    sv_src = src_data.get("schema_version", "?")
    if not (only_motor or only_dest or differing or sv_dst != sv_src):
        return []
    sha_dst = hashlib.sha256(dst.read_bytes()).hexdigest()[:12]
    sha_src = hashlib.sha256(src.read_bytes()).hexdigest()[:12]
    return [
        "[WARN] config/agents.json: PROTEGIDO (propiedad del destino, no se sobrescribe)"
        f" | schema_version destino={sv_dst} motor={sv_src}"
        f" | claves solo en motor: {_short_names(only_motor)}"
        f" | claves solo en destino: {_short_names(only_dest)}"
        f" | claves distintas: {_short_names(differing)}"
        f" | sha256[:12] destino={sha_dst} motor={sha_src}",
        "[HINT] para adoptar el catalogo del motor, revisa el diff y ejecuta: "
        f"AGENT_PROJECT_ROOT={dest_root.as_posix()} python "
        f"{motor_root.as_posix()}/.agent/agents_config.py --migrate --dry-run",
    ]


def _hooks_replacement_warning(rel: str, src: Path, dst: Path) -> str | None:
    """Warn when replacing ``dst`` would drop content beyond the motor's stub.

    Before: the plan has an UPDATE for ``rel``; ``src`` is the motor's file.
    During: read-only; compares the top-level keys of both JSON objects.
    After: a [WARN] naming the keys that will be lost and the backup location, or None
           when the destination has nothing beyond the motor's keys.
    """
    where = f"backup -> {PLAN_BACKUP_PLACEHOLDER}/{rel}"
    dst_data, err = _load_json_object(dst)
    if dst_data is None:
        return f"[WARN] {rel}: el fichero que se reemplaza no es JSON legible ({err}); {where}"
    src_data, _ = _load_json_object(src)
    extra = set(dst_data) - set(src_data or {})
    if not extra:
        return None
    return (
        f"[WARN] {rel}: el reemplazo pierde claves del destino fuera del stub del "
        f"motor: {_short_names(extra)}; {where}"
    )


def _planned_flip(
    template_agent: Path, project_agent: Path, entries: list[tuple[str, str, str]]
) -> tuple[str, str, str] | None:
    """Announce the ``engine-dev`` -> ``host-project`` rewrite of ``config/agents.json``.

    Before: ``entries`` already holds the COPY/UPDATE/SAME/PROTECT decisions.
    During: read-only. The file that will exist after the copy is the motor's when the
            plan COPIES it, otherwise the destination's own; if its ``active_profile``
            is ``engine-dev`` the real run flips it (saving a backup first when the
            destination already owned the file).
    After: a ``("FLIP", rel, reason)`` entry, or None when nothing will be rewritten.
    """
    rel = "config/agents.json"
    copied = any(a == "COPY" and r == rel for a, r, _ in entries)
    source = (template_agent if copied else project_agent) / rel
    payload, _err = _load_json_object(source)
    if payload is None or payload.get("active_profile") != "engine-dev":
        return None
    backup = "" if copied else f"; backup -> {PLAN_BACKUP_PLACEHOLDER}/{rel}"
    return ("FLIP", rel, f"active_profile engine-dev -> host-project{backup}")


def build_sync_plan(
    template_agent: Path,
    project_agent: Path,
    allowlist: set[str] | None,
    residues: list[Path],
    protected_residues: list[Path],
) -> SyncPlan:
    """Compute the whole sync plan without writing anything (WOT-2026-140a).

    Before: ``residues`` / ``protected_residues`` come from
            ``detect_destination_residues``; ``project_agent`` exists.
    During: a quiet dry-run pass of ``copy_tree`` yields the COPY/UPDATE/SAME/PROTECT
            entries (the SAME classifier the real pass uses); class-protected residues
            become PROTECT; the git-tracked filter turns tracked residues into PROTECT
            and the rest into PRUNE; warnings are derived from the entries.
    After: returns the sorted ``SyncPlan``. Raises ``OSError`` only if the tree cannot
           be read (the caller reports it as preflight P6).
    """
    plan = SyncPlan()
    copy_tree(
        template_agent,
        project_agent,
        dry_run=True,
        allowlist=allowlist,
        plan=plan.entries,
        quiet=True,
    )
    for rel in protected_residues:
        plan.entries.append(
            ("PROTECT", rel.as_posix(), "class config/context: residuo no podado")
        )
    if residues:
        plan.safe_residues = _filter_git_tracked_residues(
            project_agent.parent, project_agent, residues, plan=plan.entries
        )
    for rel in plan.safe_residues:
        plan.entries.append(("PRUNE", rel.as_posix(), "residuo sin seguimiento git"))
    flip = _planned_flip(template_agent, project_agent, plan.entries)
    if flip is not None:
        plan.entries.append(flip)
    plan.entries.sort(key=lambda entry: (entry[0], entry[1]))
    motor_root, dest_root = template_agent.parent, project_agent.parent
    for action, rel, _reason in plan.entries:
        if action == "UPDATE" and rel in BACKUP_ON_UPDATE_FILES:
            warning = _hooks_replacement_warning(
                rel, template_agent / rel, project_agent / rel
            )
            if warning:
                plan.warnings.append(warning)
        elif action == "PROTECT" and rel in DESTINATION_NOCLOBBER_FILES:
            plan.warnings.extend(
                _agents_divergence_lines(
                    template_agent / rel, project_agent / rel, motor_root, dest_root
                )
            )
    return plan


def print_sync_plan(plan: SyncPlan) -> None:
    """Print the plan in the fixed ``[PLAN]`` format (same text in dry-run and real).

    Before: ``plan`` is sorted by ``(action, rel)``.
    During: one line per non-SAME entry, then the summary counts, then the warnings.
    After: stdout holds a deterministic block; nothing is written to disk.
    """
    names = ("COPY", "UPDATE", "PROTECT", "PRUNE", "SAME", "FLIP")
    counts = dict.fromkeys(names, 0)
    for action, rel, reason in plan.entries:
        if action in counts:
            counts[action] += 1
        if action != "SAME":
            print(f"[PLAN] {action:<7} {rel}  ({reason})")
    print("[PLAN] summary: " + " ".join(f"{n}={counts[n]}" for n in names))
    for line in plan.warnings:
        print(line)


def _settings_preflight_problem(destination_root: Path) -> str | None:  # noqa: C901
    """Validate an existing settings shape before install or sync writes.

    Before: ``destination_root/.claude/settings.json`` may be absent or contain
        any JSON value and malformed hook structures.
    During: reads the file once with BOM tolerance and validates the object,
        hooks map, event lists, entry objects, matcher fields, hook lists, and
        ``type: command`` commands (string, UTF-8-encodable). Non-command hook
        types stay untouched: the portability gate ignores them, so blocking
        them here would break "gate-empty is never blocked by P8".
        No filesystem writes or subprocesses occur.
    After: returns a P8 diagnostic for the first invalid shape, or ``None`` when
        the file is absent or structurally safe for managed-hook propagation.
    """
    settings_path = destination_root / ".claude" / "settings.json"
    if not settings_path.exists():
        return None
    try:
        settings = json.loads(settings_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, RecursionError) as exc:
        return f"P8: settings.json ilegible ({exc})"
    if not isinstance(settings, dict):
        return "P8: settings.json no es un objeto JSON"
    hooks = settings.get("hooks", {})
    if not isinstance(hooks, dict):
        return "P8: settings.json hooks no es un objeto JSON"
    for event, entries in hooks.items():
        if not isinstance(entries, list):
            return f"P8: settings.json hooks.{event} no es una lista"
        for index, entry in enumerate(entries):
            if not isinstance(entry, dict):
                return f"P8: settings.json hooks.{event}[{index}] no es un objeto"
            if "matcher" in entry and not isinstance(entry["matcher"], str):
                return f"P8: settings.json hooks.{event}[{index}].matcher no es texto"
            hook_list = entry.get("hooks", [])
            if not isinstance(hook_list, list):
                return f"P8: settings.json hooks.{event}[{index}].hooks no es una lista"
            for hook_index, hook in enumerate(hook_list):
                if not isinstance(hook, dict):
                    return (
                        f"P8: settings.json hooks.{event}[{index}].hooks["
                        f"{hook_index}] no es un objeto"
                    )
                problem = _hook_command_problem(hook)
                if problem is not None:
                    return (
                        f"P8: settings.json hooks.{event}[{index}].hooks["
                        f"{hook_index}] {problem}"
                    )
    return None


def run_sync_preflight(
    template_agent: Path,
    project_agent: Path,
    plan: SyncPlan,
    ticket_prefix: str | None = None,
    auto_yes: bool = False,
) -> list[str]:
    """Check, read-only, that the sync can finish without leaving a half-done destination.

    Before: ``plan`` was computed by ``build_sync_plan``.
    During: P2 the ``hooks_config.json`` that will exist after the plan (the motor's if
            it will be copied/updated, the destination's otherwise) is a valid dict;
            P4 ``.agent/`` is writable, no planned write lands on a type conflict or a
            link (``_write_target_problems``), and, when a backup is planned,
            ``runtime`` and ``runtime/sync_backups`` are real directories; P7 (126a-1)
            without ``--prefix`` the motor link, if it exists, is readable (an
            unreadable one would lose its ticket_prefix). (P1, P3 and
            P5 are non-blocking: they surface as [WARN]/[NOTE] lines; P6, an
            unreadable tree, is raised by ``build_sync_plan``.)
    After: returns the list of failure messages (empty = go). Writes nothing.
    """
    failures: list[str] = []
    hooks_rel = HOOKS_CONFIG_REL.as_posix()
    action = next((a for a, rel, _ in plan.entries if rel == hooks_rel), None)
    from_motor = action in ("COPY", "UPDATE")
    hooks_file = (template_agent if from_motor else project_agent) / HOOKS_CONFIG_REL
    side = "origen" if from_motor else "destino"
    if not hooks_file.is_file():
        failures.append(
            f"P2: no habra hooks_config.json valido tras el plan (falta en {side})"
        )
    else:
        payload, err = _load_json_object(hooks_file)
        problem = (
            f"no se puede leer: {err}"
            if payload is None
            else _hooks_payload_problem(payload)
        )
        if problem is not None:
            failures.append(f"P2: hooks_config.json de {side} {problem}")
    if not os.access(project_agent, os.W_OK):
        failures.append(f"P4: {project_agent} no es escribible")
    failures.extend(
        _write_target_problems(template_agent, project_agent, plan, ticket_prefix)
    )
    if any(PLAN_BACKUP_PLACEHOLDER in reason for _a, _r, reason in plan.entries):
        problem = SyncBackup(project_agent).chain_problem()
        if problem is not None:
            failures.append(f"P4: {problem}")
    link_problem = _link_prefix_problem(
        project_agent / "config" / "motor_destination_link.json", ticket_prefix
    )
    if link_problem is not None:
        failures.append(link_problem)
    settings_problem = _settings_preflight_problem(project_agent.parent)
    if settings_problem is not None:
        failures.append(f"{settings_problem}; no se ejecuta ningun paso del sync")
    if any(action == "FLIP" for action, _rel, _reason in plan.entries) and not auto_yes:
        failures.append(
            "P9: active_profile engine-dev requiere --yes; no se ejecuta ningun paso del sync"
        )
    return failures


def _escapes_boundary(path: Path, boundary: Path) -> bool:
    """True when the link at ``path`` is broken or resolves outside ``boundary``.

    Before: ``path`` is a symlink / junction (or any existing path).
    During: ``resolve(strict=True)``; a dangling or looping link cannot be resolved.
    After: True for an unresolvable path or one not under ``boundary.resolve()``.
    """
    try:
        resolved = path.resolve(strict=True)
        return not resolved.is_relative_to(boundary.resolve())
    except OSError:
        return True


def _collect_write_targets(
    template_agent: Path,
    project_agent: Path,
    plan: SyncPlan,
    ticket_prefix: str | None,
) -> list[tuple[Path, bool]]:
    """List every destination file the sync (re)writes, relative to the destination root.

    Before: ``plan`` holds the COPY / UPDATE / FLIP entries to be written.
    During: read-only. Plan entries (flag True) plus the auxiliary steps that rewrite
            their file whenever they run (flag False): the motor link, ``.gitignore``,
            ``.claude/settings.json``, ``memory_rules.md`` (motor ships one),
            ``repomix.config.json`` (motor ships the template) and ``PROJECT.md``
            (only with a ticket prefix). ``glossary.md`` is listed when
            ``glossary_needs_write`` says so. Create-only-if-absent steps
            (microagents, audits/system_health) are listed only while their path is
            absent, i.e. exactly when the step would write.
    After: ``[(relative path, is_plan_entry)]``.
    """
    agent_name = project_agent.name
    targets = [
        (Path(agent_name) / rel, True)
        for action, rel, _reason in plan.entries
        if action in ("COPY", "UPDATE", "FLIP")
    ]
    aux = [
        Path(agent_name) / "config" / "motor_destination_link.json",
        Path(".gitignore"),
        Path(".claude") / "settings.json",
    ]
    if (template_agent / "runtime" / "memory" / "memory_rules.md").exists():
        aux.append(Path(agent_name) / "runtime" / "memory" / "memory_rules.md")
    template_root = template_agent.parent
    templates = template_root / "agent_system" / "templates"
    if (templates / "repomix.config.json").exists():
        aux.append(Path("repomix.config.json"))
    destination_root = project_agent.parent
    if (templates / "gitleaks.config.toml").exists() and not (
        destination_root / ".gitleaks.toml"
    ).exists():
        aux.append(Path(".gitleaks.toml"))
    project_md = destination_root / "PROJECT.md"
    if ((templates / "PROJECT_TEMPLATE.md").exists() and not project_md.exists()) or (
        ticket_prefix and project_md.exists()
    ):
        aux.append(Path("PROJECT.md"))
    # WOT-2026-148a ronda 2: los pasos "crear si falta" tambien escriben (un enlace
    # colgante cuenta como ausente y `shutil.copy2` lo sigue): entran en el conjunto
    # exactamente cuando el paso escribiria.
    agent_rel = Path(agent_name)
    if glossary_needs_write(template_root, project_agent):
        aux.append(agent_rel / "glossary.md")
    if (templates / "microagents").exists():
        aux.extend(
            agent_rel / "microagents" / doc.name
            for doc in sorted((templates / "microagents").glob("*.md"))
            if not (project_agent / "microagents" / doc.name).exists()
        )
    if not (project_agent / "audits" / "system_health").exists():
        aux.append(agent_rel / "audits" / "system_health")
    if not (project_agent / "config" / "destination_context.json").exists():
        aux.append(agent_rel / "config" / "destination_context.json")
    return targets + [(rel, False) for rel in aux]


def _one_target_problems(
    dest_root: Path, project_agent: Path, rel_path: Path, is_plan: bool
) -> dict[Path, str]:
    """P4 findings for one write target (see ``_write_target_problems``).

    Before: ``rel_path`` is relative to ``dest_root``; ``is_plan`` says it is a plan entry.
    During: read-only checks of the target and of each existing ancestor.
    After: ``{offending path: message}``; empty when the write can land.
    """
    parts = rel_path.parts
    under_agent = parts[0] == project_agent.name
    boundary = project_agent if under_agent else dest_root
    # `.agent/` itself may be a junction on purpose: links are judged below it.
    first_link_depth = 2 if under_agent else 1
    found: dict[Path, str] = {}
    target = dest_root / rel_path
    shown = rel_path.as_posix()
    if not is_plan and is_link_like(target):
        found[target] = (
            f"P4: {shown} es un symlink o junction (el sync escribiria a traves de el)"
        )
    elif target.is_dir():
        found[target] = f"P4: {shown} es un directorio y se esperaba un fichero"
    for depth in range(1, len(parts)):
        ancestor = dest_root.joinpath(*parts[:depth])
        if not (ancestor.exists() or ancestor.is_symlink()):
            break
        name = "/".join(parts[:depth])
        if not ancestor.is_dir():
            found[ancestor] = f"P4: {name} existe y no es un directorio"
        elif depth >= first_link_depth and is_link_like(ancestor):
            if is_plan or under_agent:
                found[ancestor] = (
                    f"P4: {name} es un symlink o junction "
                    "(el sync escribiria a traves de el)"
                )
            elif _escapes_boundary(ancestor, boundary):
                found[ancestor] = (
                    f"P4: {name} es un symlink o junction roto o que sale del destino"
                )
    return found


def _write_target_problems(
    template_agent: Path,
    project_agent: Path,
    plan: SyncPlan,
    ticket_prefix: str | None = None,
) -> list[str]:
    """Find destination paths the sync's writes cannot safely land on (P4).

    Before: ``plan`` holds the COPY / UPDATE / FLIP entries to be written.
    During: read-only, over ``_collect_write_targets``. An existing target that is a
            directory (plain or a link/junction to one) fails; so does an existing
            ancestor that is not a directory. Auxiliary targets outside ``.agent/``
            fail when the target or an ancestor below the destination is any link,
            whether internal, dangling, or resolving outside it.
            WOT-2026-148a (policy H4, fail-closed): every write target UNDER ``.agent/``
            (plan entries and the auxiliary steps: motor link, memory_rules.md,
            glossary.md, microagents, audits) fails through ANY symlink/junction
            ancestor below ``.agent/`` (internal or external, any directory; ``.agent/``
            itself MAY be a junction), and so does a PRUNE entry (it would delete
            through the link); a residue that IS the link is fine.
    After: one message per distinct offending path; ``[]`` when every write can land.
    """
    dest_root = project_agent.parent
    problems: dict[Path, str] = {}
    for rel_path, is_plan in _collect_write_targets(
        template_agent, project_agent, plan, ticket_prefix
    ):
        for path, message in _one_target_problems(
            dest_root, project_agent, rel_path, is_plan
        ).items():
            problems.setdefault(path, message)
    for action, rel, _reason in plan.entries:
        bad = link_in_chain(project_agent, Path(rel)) if action == "PRUNE" else None
        if bad is not None:
            name = bad.relative_to(dest_root).as_posix()
            problems.setdefault(
                bad,
                f"P4: {name} es un symlink o junction "
                "(el sync borraria a traves de el)",
            )
    return [problems[path] for path in sorted(problems, key=str)]


def install_agent_system(  # noqa: C901
    template_agent: Path,
    project_agent: Path,
    ticket_prefix: str | None = None,
    dry_run: bool = False,
    auto_yes: bool = False,
    require_yes_for_profile_flip: bool = False,
    untrack_existing: bool = False,
) -> int:
    print("[INSTALL] Agent System from orquestador_de_agentes/")

    motor_root = template_agent.parent
    try:
        motor_root = _ensure_non_bare_motor_checkout(motor_root)
    except MotorCheckoutError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1

    if project_agent.exists():
        print(f"[WARN] {project_agent} already exists. Use --sync to update.")
        return 1

    settings_problem = _settings_preflight_problem(project_agent.parent)
    if settings_problem is not None:
        print(f"[PREFLIGHT] FAIL {settings_problem}")
        print("[PREFLIGHT] install abortado: no se ha modificado nada.")
        return 1

    source_agents, _source_agents_error = _load_json_object(
        template_agent / "config" / "agents.json"
    )
    if (
        require_yes_for_profile_flip
        and not dry_run
        and not auto_yes
        and source_agents
        and source_agents.get("active_profile") == "engine-dev"
    ):
        print(
            "[PREFLIGHT] FAIL P9: active_profile engine-dev requiere --yes; "
            "no se ejecuta ningun paso del install"
        )
        return 1

    if dry_run:
        print(f"[DRY-RUN] Would create {project_agent}")

    if not dry_run:
        project_agent.mkdir(parents=True, exist_ok=True)

    # WOT-2026-016p: protect the destination from versioning regenerable
    # projections before any of them get written.
    # WOT-2026-020t: pass motor_root so collaboration is gitignored only in
    # destinations, never in the motor itself.
    ensure_destination_projections_ignored(
        project_agent.parent, dry_run=dry_run, motor_root=template_agent.parent
    )
    # WOT-2026-020t: un-tracking is OPT-IN ONLY (hard barrier). This call-site
    # runs unattended, so it must never untrack without the explicit flag.
    if untrack_existing:
        untrack_ignored_projections(
            project_agent.parent, dry_run=dry_run, motor_root=template_agent.parent
        )

    # Read allowlist from MANIFEST.workspace
    template_root = template_agent.parent
    allowlist = read_manifest_allowlist(template_root)
    if allowlist:
        print(f"[INSTALL] Using MANIFEST.workspace: {len(allowlist)} allowed paths")
    else:
        print("[WARN] MANIFEST.workspace not found, using legacy copy-all behavior")

    copied = copy_tree(
        template_agent, project_agent, dry_run=dry_run, allowlist=allowlist
    )
    flip_profile_in_destination(project_agent, dry_run=dry_run)

    # Write motor-destination link file
    motor_version = get_manifest_version(template_agent)
    destination_root = project_agent.parent
    motor_sha = get_motor_head_sha(motor_root)
    write_motor_destination_link(
        project_agent=project_agent,
        motor_root=motor_root,
        destination_root=destination_root,
        motor_version=motor_version,
        ticket_prefix=ticket_prefix,
        dry_run=dry_run,
        motor_sha=motor_sha,
    )

    # Copy PROJECT_TEMPLATE.md as PROJECT.md (only if not exists)
    copy_project_template(
        template_root, destination_root, prefix=ticket_prefix, dry_run=dry_run
    )

    # Write ticket prefix to PROJECT.md if provided
    if ticket_prefix:
        _write_prefix_to_project_md(destination_root, ticket_prefix, dry_run=dry_run)

    # Copy knowledge docs (glossary, microagents)
    copy_knowledge_docs(template_root, project_agent, dry_run=dry_run)

    # Sync portable memory rules (engine/meta wings) from motor
    sync_memory_rules(template_agent, project_agent, dry_run=dry_run)

    # Provision destination bootstrap context and config
    copy_destination_bootstrap(project_agent, dry_run=dry_run)

    # Copy repomix.config.json to destination workspace root
    copy_repomix_config(template_root, destination_root, dry_run=dry_run)

    # Seed a portable .gitleaks.toml to the destination (no-clobber)
    copy_gitleaks_config(template_root, destination_root, dry_run=dry_run)

    if not propagate_managed_claude_hooks(destination_root, dry_run=dry_run):
        print("[ERROR] Managed Claude hooks could not be migrated; install aborted.")
        return 1

    integrity_ok = ensure_hooks_config_integrity(project_agent, dry_run=dry_run)

    if dry_run:
        # Count actual files (copied now contains per-file paths after WOT-2026-025g).
        file_count = len(copied)
        print(f"\n[DRY-RUN] Install plan: {file_count} files would be copied.")
        return 0

    # Validate hooks config integrity (critical for "no drift" policy)
    if not integrity_ok:
        print("[ERROR] Hooks config integrity check failed. Install aborted.")
        return 1

    # Invoke host setup hook if present
    rc = _maybe_invoke_host_setup(
        project_agent.parent, auto_yes=auto_yes, dry_run=dry_run
    )
    if rc != 0:
        print("[install] Host setup failed; aborting install.", file=sys.stderr)
        return rc

    print(f"\n[SUCCESS] Agent System installed at {project_agent}")
    return 0


def sync_agent_system(  # noqa: C901
    template_agent: Path,
    project_agent: Path,
    ticket_prefix: str | None = None,
    dry_run: bool = False,
    strict_sync: bool = False,
    prune: bool = False,
    auto_yes: bool = False,
    require_yes_for_profile_flip: bool = False,
    untrack_existing: bool = False,
) -> int:
    """Sync the destination ``.agent/`` from the motor without clobbering its config.

    Before: ``project_agent`` exists (else rc=1); ``template_agent`` is the motor's
            ``.agent/``; git state of the destination is irrelevant.
    During: version prints -> residues -> read-only PLAN (``[PLAN]`` block, identical
            in dry-run and real) -> PREFLIGHT (rc=1 and zero writes on failure, also
            in dry-run) -> copy per the per-path policy (backups under
            ``runtime/sync_backups``) -> profile flip -> link/template/bootstrap steps
            -> hooks integrity -> backup retention -> host-setup hook -> prune (the
            last destructive step) -> link postcondition.
    After: 0 on success (dry-run: 0 and nothing written); 1 when the plan or preflight
           fails, hooks integrity fails, the host-setup hook returns non-zero (that rc
           is propagated), or the motor link vanished. On every early return before
           the copy the destination is byte-identical to what it was.
    """
    print("[SYNC] Agent System from orquestador_de_agentes/")

    motor_root = template_agent.parent
    try:
        motor_root = _ensure_non_bare_motor_checkout(motor_root)
    except MotorCheckoutError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1

    if not project_agent.exists():
        print("[ERROR] Project .agent/ not found. Run --install first.")
        return 1

    manifest_version = get_manifest_version(template_agent)
    if manifest_version:
        print(f"[INFO] Template version: {manifest_version}")
    else:
        print("[WARN] Template version manifest not found.")

    current_manifest = read_json(project_agent / VERSION_MANIFEST_NAME)
    if current_manifest:
        current_version = current_manifest.get("version") or current_manifest.get(
            "agent_core_version", "unknown"
        )
        print(f"[INFO] Current project version: {current_version}")

    # Read allowlist from MANIFEST.workspace
    template_root = template_agent.parent
    allowlist = read_manifest_allowlist(template_root)
    if allowlist:
        print(f"[SYNC] Using MANIFEST.workspace: {len(allowlist)} allowed paths")
    else:
        print("[WARN] MANIFEST.workspace not found, using legacy copy-all behavior")

    protected_residues: list[Path] = []
    residues = detect_destination_residues(
        template_agent, project_agent, protected_out=protected_residues
    )
    if residues:
        print(f"[WARN] Destination residues detected: {len(residues)}")
        for rel in residues:
            print(f"  - {rel.as_posix()}")
    else:
        print("[OK] No destination residues detected.")

    # WOT-2026-140a: PLAN + PREFLIGHT, both read-only and BEFORE the first write.
    # Medido 2026-10-31: con un hooks_config.json invalido en el motor, el sync
    # anterior copiaba, podaba y SOLO ENTONCES salia con rc=1 (y el dry-run daba
    # rc=0). El mismo bloque `[PLAN]` se imprime en dry-run y en real; el real lo
    # ejecuta despues, y la poda va la ULTIMA de las operaciones destructivas.
    try:
        plan = build_sync_plan(
            template_agent, project_agent, allowlist, residues, protected_residues
        )
    except OSError as exc:
        print(f"[PREFLIGHT] FAIL P6: no se pudo calcular el plan: {exc}")
        print("[PREFLIGHT] sync abortado: no se ha modificado nada.")
        return 1
    print_sync_plan(plan)
    failures = run_sync_preflight(
        template_agent,
        project_agent,
        plan,
        ticket_prefix,
        auto_yes=(auto_yes or not require_yes_for_profile_flip or dry_run),
    )
    if failures:
        for failure in failures:
            print(f"[PREFLIGHT] FAIL {failure}")
        print("[PREFLIGHT] sync abortado: no se ha modificado nada.")
        return 1
    print("[PREFLIGHT] OK")

    # WOT-2026-016p: existing destinations get the projection guard on sync.
    # WOT-2026-020t: pass motor_root so collaboration is gitignored only in
    # destinations, never in the motor itself.
    ensure_destination_projections_ignored(
        project_agent.parent, dry_run=dry_run, motor_root=motor_root
    )
    # WOT-2026-020t: un-tracking is OPT-IN ONLY (hard barrier). This call-site
    # runs unattended, so it must never untrack without the explicit flag.
    if untrack_existing:
        untrack_ignored_projections(
            project_agent.parent, dry_run=dry_run, motor_root=motor_root
        )

    backup = None if dry_run else SyncBackup(project_agent)
    agents_json_preexisting = (project_agent / "config" / "agents.json").exists()
    copied = copy_tree(
        template_agent,
        project_agent,
        dry_run=dry_run,
        allowlist=allowlist,
        backup=backup,
    )
    # El flip solo respalda un agents.json que el destino YA tenia: si acaba de
    # depositarse la semilla no hay nada que perder.
    flip_profile_in_destination(
        project_agent,
        dry_run=dry_run,
        backup=backup if agents_json_preexisting else None,
    )

    # Write motor-destination link file (idempotent update)
    motor_version = get_manifest_version(template_agent)
    destination_root = project_agent.parent
    motor_sha = get_motor_head_sha(motor_root)
    write_motor_destination_link(
        project_agent=project_agent,
        motor_root=motor_root,
        destination_root=destination_root,
        motor_version=motor_version,
        ticket_prefix=ticket_prefix,
        dry_run=dry_run,
        motor_sha=motor_sha,
    )
    # WOT-2026-053f: testigo para la postcondicion del final. Se mide el ARTEFACTO
    # (existe el fichero tras escribirlo) y no el hecho de haber llamado a la
    # funcion: asi la barrera compara "estaba" contra "sigue estando" y no puede
    # dar por escrito algo que nunca aterrizo.
    link_written = (
        not dry_run
        and (project_agent / "config" / "motor_destination_link.json").is_file()
    )

    # Copy PROJECT_TEMPLATE.md as PROJECT.md (only if not exists)
    copy_project_template(
        template_root, destination_root, prefix=ticket_prefix, dry_run=dry_run
    )

    # Update PROJECT.md with ticket prefix if provided
    if ticket_prefix:
        _write_prefix_to_project_md(destination_root, ticket_prefix, dry_run=dry_run)

    # Copy knowledge docs (glossary, microagents)
    copy_knowledge_docs(template_root, project_agent, dry_run=dry_run)

    # Sync portable memory rules (engine/meta wings) from motor
    sync_memory_rules(template_agent, project_agent, dry_run=dry_run)

    # Provision destination bootstrap context and config
    copy_destination_bootstrap(project_agent, dry_run=dry_run)

    # Copy repomix.config.json to destination workspace root (idempotent)
    copy_repomix_config(template_root, destination_root, dry_run=dry_run)

    # Seed a portable .gitleaks.toml to the destination (no-clobber, idempotent)
    copy_gitleaks_config(template_root, destination_root, dry_run=dry_run)

    if not propagate_managed_claude_hooks(destination_root, dry_run=dry_run):
        print("[ERROR] Managed Claude hooks could not be migrated; sync aborted.")
        return 1

    integrity_ok = ensure_hooks_config_integrity(project_agent, dry_run=dry_run)

    # WOT-2026-140a: la integridad se exige ANTES de la poda (el preflight ya la
    # garantiza para el fichero que quedara; esto es la postcondicion barata). La
    # poda es la ULTIMA operacion destructiva de verdad: va despues de la retencion
    # de backups y del host-setup (que puede abortar con rc != 0), de modo que un
    # fallo de cualquiera de los dos ya no deja la poda hecha.
    if not dry_run and not integrity_ok:
        print("[ERROR] Hooks config integrity check failed. Sync aborted.")
        return 1

    if backup is not None and backup.saved:
        backup.apply_retention()

    # Policy: "no drift" -- remove the planned residues (strict, default). --prune
    # asks interactively which of the planned candidates to remove. The git-tracked
    # filter already ran while planning (it only ever prunes untracked residues).
    selected = plan.safe_residues

    if dry_run:
        pruned = _prune_selected_residues(project_agent, selected, dry_run)
        # Count actual files (copied now contains per-file paths after 025g)
        file_count = len(copied)
        print(f"\n[DRY-RUN] Sync plan: {file_count} files would be copied/updated.")
        print(f"[DRY-RUN] Residues detected: {len(residues)}")
        if pruned:
            mode = "interactive" if prune else "automatic (strict)"
            print(f"[DRY-RUN] Residues selected for cleanup ({mode}): {len(pruned)}")
        else:
            print("[DRY-RUN] Residues selected for cleanup: 0")
        return 0

    print("[OK] Hooks config integrity verified.")

    # Invoke host setup hook if present
    rc = _maybe_invoke_host_setup(
        project_agent.parent, auto_yes=auto_yes, dry_run=dry_run
    )
    if rc != 0:
        print("[sync] Host setup failed; aborting sync.", file=sys.stderr)
        return rc

    if selected and prune:
        selected = _select_residues_interactive(selected)
    _prune_selected_residues(project_agent, selected, dry_run)

    # WOT-2026-053f: POSTCONDICION. Un `[SUCCESS]` sobre un destino HUERFANO es la
    # peor clase de recibo: rc=0 mientras el destino pierde su unica via de resolver
    # `motor_root`. Ocurrio de verdad el 2026-08-09 (el sync escribio el link y lo
    # podo en la misma corrida). La exencion de arriba impide la causa; esta barrera
    # impide el FALSO VERDE si alguna vez vuelve a desaparecer por otra via.
    # No aplica en dry-run: ahi no se ha escrito nada por diseno.
    # ALCANCE DECLARADO: la barrera exige el link solo si ESTA corrida lo escribio
    # (`link_written`). No basta con "no existe": `sync_agent_system` se invoca en
    # tests con un `template_agent` SINTETICO cuyo `parent` no es el motor real, y
    # ahi el link legitimamente no aterriza en `project_agent`. Exigirlo siempre
    # abortaria esa ruta con rc=1 y volveria FALSO VERDE al test hermano
    # `test_sync_preserves_destination_contract_formation_end_to_end`, que asierta
    # `rc == 0` A PROPOSITO (un abort a medias dejaria los ficheros intactos y el
    # test mediria una corrida truncada). Lo que esta barrera caza es la DESAPARICION
    # -- escrito y luego podado --, que es el fallo real de 2026-08-09.
    if not dry_run and link_written:
        link_file = project_agent / "config" / "motor_destination_link.json"
        if not link_file.is_file():
            print(
                "[sync] ERROR: el sync termino sin dejar "
                f"{link_file}. El destino queda HUERFANO: ese link es la unica via "
                "por la que resuelve `motor_root` (el motor no se copia al destino) "
                "y es UNTRACKED, asi que git NO lo recupera. Revisa si el calculo de "
                "residuos lo poda (WOT-2026-053f) antes de volver a sincronizar.",
                file=sys.stderr,
            )
            return 1

    print(
        f"\n[SUCCESS] Agent System synced. "
        f"Local dirs preserved: {', '.join(sorted(LOCAL_DIRS))}"
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Install or sync the Agent System from orquestador_de_agentes/.agent"
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--install", action="store_true", help="Initial setup")
    group.add_argument("--sync", action="store_true", help="Sync updates")
    parser.add_argument(
        "--source",
        type=Path,
        help="Path to orquestador_de_agentes template (auto-detected if omitted)",
    )
    parser.add_argument(
        "--dest",
        type=Path,
        default=Path.cwd(),
        help="Project root destination (default: current directory)",
    )
    parser.add_argument(
        "--prefix",
        type=str,
        default=None,
        help="Ticket prefix for destination namespace (e.g., 'XXX' for 'XXX-YYYY-NNN')",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview changes without copying or deleting",
    )
    # Prune options: mutually exclusive
    prune_group = parser.add_mutually_exclusive_group()
    prune_group.add_argument(
        "--prune",
        action="store_true",
        help="Interactively choose which destination residues to delete",
    )
    prune_group.add_argument(
        "--strict-sync",
        action="store_true",
        help="Explicit strict sync (deprecated: this is now the default)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Keep for backward compatibility (no longer blocks sync)",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="Skip interactive confirmation for host-setup hook (CI mode)",
    )
    parser.add_argument(
        "--allow-motor-repoint",
        action="store_true",
        help="Allow an explicit source/link motor repoint after verification",
    )
    parser.add_argument(
        "--untrack-existing",
        action="store_true",
        help=(
            "WOT-2026-020t opt-in: also remove already-tracked managed projections "
            "from the destination's git index (index only, worktree intact, nothing "
            "committed). NEVER runs without this flag."
        ),
    )
    return parser


def detect_template_root(user_source: Path | None) -> Path:
    if user_source:
        candidate = user_source.resolve()
        if (candidate / ".agent" / "agent_controller.py").exists():
            return candidate
        raise FileNotFoundError(
            f"Provided source does not contain a valid .agent tree: {candidate}"
        )

    candidate = TEMPLATE_ROOT.resolve()
    if (candidate / ".agent" / "agent_controller.py").exists():
        return candidate

    raise FileNotFoundError(
        "Could not detect orquestador_de_agentes template. Provide --source manually."
    )


def _normalized_source_path(path: Path) -> str:
    """Normalize a source path for ownership comparisons across Windows forms.

    Before: ``path`` is a candidate source or declared motor path.
    During: resolves the path and applies the platform's case normalization.
    After: returns one comparison string, or propagates ``OSError`` so callers
        can fail closed when the path cannot be resolved.
    """
    raw = str(path)
    if raw.startswith("\\\\?\\UNC\\"):
        raw = "\\\\" + raw[len("\\\\?\\UNC\\") :]
    elif raw.startswith("\\\\?\\"):
        raw = raw[len("\\\\?\\") :]
    elif raw.startswith("\\?\\"):
        raw = raw[len("\\?\\") :]
    resolved = str(Path(raw).resolve())
    if resolved.startswith("\\\\?\\UNC\\"):
        resolved = "\\\\" + resolved[len("\\\\?\\UNC\\") :]
    elif resolved.startswith("\\\\?\\"):
        resolved = resolved[len("\\\\?\\") :]
    elif resolved.startswith("\\?\\"):
        resolved = resolved[len("\\?\\") :]
    return os.path.normcase(os.path.normpath(resolved))


def _is_primary_git_checkout(template_root: Path) -> bool:
    """Accept a source without a link only when it is Git's primary worktree.

    Before: ``template_root`` is a resolved candidate source not already owned by
    the destination link.
    During: queries ``git worktree list --porcelain`` and compares the candidate
    with the first (primary) worktree after path normalization.
    After: returns True for Git's first (primary) worktree, including a detached
        primary HEAD; returns False for secondary, untracked or ambiguous
        checkouts so the caller can require the explicit repoint override.
    """

    def git_output(*args: str) -> tuple[int, str]:
        result = subprocess.run(  # noqa: S603
            ["git", "-C", str(template_root), *args],  # noqa: S607
            capture_output=True,
            text=True,
            check=False,
        )
        return result.returncode, result.stdout.strip()

    try:
        inside_rc, inside = git_output("rev-parse", "--is-inside-work-tree")
    except OSError:
        return False
    if inside_rc != 0 or inside != "true":
        return False
    try:
        worktree_rc, worktree_text = git_output("worktree", "list", "--porcelain")
    except OSError:
        return False
    if worktree_rc != 0:
        return False
    worktrees = [
        line.removeprefix("worktree ").strip()
        for line in worktree_text.splitlines()
        if line.startswith("worktree ")
    ]
    try:
        return bool(worktrees) and _normalized_source_path(
            template_root
        ) == _normalized_source_path(Path(worktrees[0]))
    except OSError:
        return False


def _source_repoint_problem(
    template_root: Path, dest: Path, allow_motor_repoint: bool
) -> str | None:
    """Return a self-service error before a source can repoint a destination link.

    Before: ``template_root`` is the requested source and ``dest`` is the
        destination; an existing link may be absent, readable, or corrupt.
    During: preserves the distinction between missing and unreadable links,
        rejects a relative ``motor_root`` (no single verifiable base: the
        runtime readers resolve it against the process cwd), compares
        normalized owned paths, then checks Git's primary worktree. No writes
        occur.
    After: returns ``None`` only for an explicit override, an exact readable
        link match, or a primary Git worktree; otherwise returns P10.
    """
    if allow_motor_repoint:
        return None
    link = dest / ".agent" / "config" / "motor_destination_link.json"
    if link.exists():
        result = _read_motor_link(link)
        if result.state == "UNREADABLE":
            return (
                "P10: motor_destination_link.json existente es ilegible; "
                "repara el link o repite con --allow-motor-repoint tras verificarlo"
            )
        if result.state == "OK":
            motor_root = result.data.get("motor_root")
            if not isinstance(motor_root, str) or not motor_root:
                return (
                    "P10: motor_destination_link.json no declara un motor_root legible"
                )
            try:
                declared = Path(motor_root)
                if not (declared.is_absolute() or declared.drive or declared.root):
                    return (
                        "P10: motor_destination_link.json declara un motor_root "
                        "relativo, que no es verificable de forma unica desde el "
                        "destino; corrige el link a una ruta absoluta o repite con "
                        "--allow-motor-repoint solo tras verificar el motor"
                    )
                if _normalized_source_path(declared) == _normalized_source_path(
                    template_root
                ):
                    return None
            except OSError:
                return "P10: no se pudieron resolver las rutas del link existente"
            return (
                "P10: --source no coincide con motor_root del link existente; "
                "repite con --allow-motor-repoint solo tras verificar el motor"
            )
        return "P10: no se pudo clasificar el motor_destination_link.json existente"
    if _is_primary_git_checkout(template_root):
        return None
    return (
        "P10: --source no es el worktree principal de un checkout Git canonico; repite con "
        "--allow-motor-repoint solo tras verificar el motor"
    )


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    dest = args.dest.resolve()
    if not (dest / ".agent").exists() and not args.install:
        print(f"[ERROR] No .agent/ found at destination: {dest}")
        print("Run --install first or pass the correct --dest.")
        return 1

    try:
        template_root = detect_template_root(args.source)
    except FileNotFoundError as exc:
        print(f"[ERROR] {exc}")
        return 1

    source_problem = _source_repoint_problem(
        template_root, dest, args.allow_motor_repoint
    )
    if source_problem is not None:
        print(f"[PREFLIGHT] FAIL {source_problem}")
        return 1

    template_agent = template_root / ".agent"
    project_agent = dest / ".agent"

    print(f"[INFO] Template detected: {template_root}")
    print(f"[INFO] Destination:      {dest}")
    print(f"[INFO] Mode:            {'DRY-RUN' if args.dry_run else 'LIVE'}")
    if args.prefix:
        print(f"[INFO] Ticket prefix:    {args.prefix}")

    # Keep behavior explicit: install never touches an existing destination.
    if args.install:
        if project_agent.exists():
            print(f"[WARN] {project_agent} already exists. Use --sync for updates.")
            return 1
        return install_agent_system(
            template_agent=template_agent,
            project_agent=project_agent,
            ticket_prefix=args.prefix,
            dry_run=args.dry_run,
            auto_yes=args.yes,
            require_yes_for_profile_flip=not args.dry_run,
            untrack_existing=args.untrack_existing,
        )

    # Sync updates from template to project root.
    # The template root is canonical, but the current implementation is local-only
    # and the repository layout is fixed, so we sync using the resolved roots.
    return sync_agent_system(
        template_agent=template_agent,
        project_agent=project_agent,
        ticket_prefix=args.prefix,
        dry_run=args.dry_run,
        strict_sync=args.strict_sync,
        prune=args.prune,
        auto_yes=args.yes,
        require_yes_for_profile_flip=not args.dry_run,
        untrack_existing=args.untrack_existing,
    )


if __name__ == "__main__":
    sys.exit(main())
