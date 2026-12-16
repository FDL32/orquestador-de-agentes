#!/usr/bin/env python3
"""
destination_context.py — Generate a compact context map of a destination project.

This script lives in the motor repository (orquestador_de_agentes) and is always
invoked from there. It reads the destination's motor_destination_link.json to
resolve the link, then generates a bounded map at
<project_root>/.agent/context/destination_map.md.

The map is designed for agents arriving at a destination for the first time:
it provides identity, operational state, git posture, a filtered tree, and
extracts of key manifest files — all within a configurable byte budget and
without requiring Node, Repomix, or Graphify.

Usage:
    python scripts/destination_context.py --bootstrap --project-root <repo_destino>
    python scripts/destination_context.py --bootstrap --project-root <repo_destino> --max-bytes 102400
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType


_MOTOR_ROOT_BOOTSTRAP = Path(__file__).resolve().parent.parent
if str(_MOTOR_ROOT_BOOTSTRAP) not in sys.path:
    sys.path.insert(0, str(_MOTOR_ROOT_BOOTSTRAP))

from scripts.mark_destination_adopted import (  # noqa: E402
    classify_destination_adoption,
)


DEFAULT_MAX_BYTES = 204800  # 200 KB
CONTEXT_DIR_REL = Path(".agent") / "context"
LINK_REL = Path(".agent") / "config" / "motor_destination_link.json"
DESTINATION_MAP_NAME = "destination_map.md"
# WOT-2026-152a: the helper lives in THIS motor (the script's own location), not in
# whatever ``--project-root`` a caller passes and not on ``sys.path``.
MOTOR_LINK_MODULE_PATH = (
    Path(__file__).resolve().parent.parent / "runtime" / "motor_link.py"
)
_motor_link_module: ModuleType | None = None

# Directory basenames excluded from the filtered tree walk (matched on entry.name)
EXCLUDED_TREE_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        "__pycache__",
        ".ruff_cache",
        ".venv",
        ".session",
        ".tmp",
        "node_modules",
        ".opencode",
        ".claude",
        ".codex",
        ".claude-plugin",
        "graphify-out",
    }
)

# Relative paths (posix, from project_root) excluded from the tree walk. These
# need full-path matching because a bare basename would over-exclude (e.g. any
# "context" dir) and because entry.name never contains a slash.
EXCLUDED_TREE_RELPATHS: frozenset[str] = frozenset(
    {
        ".agent/runtime",
        ".agent/context",
        ".agent/_archive",
    }
)

# Files to extract previews for (truncatable manifest section)
KEY_DOCUMENTS: list[str] = [
    "AGENTS.md",
    "PROJECT.md",
    "README.md",
    "README",
    "CHANGELOG.md",
    "REPOSITORY_STRUCTURE.md",
]
KEY_CONFIGS: list[str] = [
    "pyproject.toml",
    "uv.lock",
    "pytest.ini",
]


def _read_link(link_path: Path) -> tuple[dict | None, str | None]:
    """Read a motor_destination_link.json through ``runtime.motor_link.read_motor_link``.

    WOT-2026-152a: same loader as ``prefix_resolver._read_link`` (two minimal
    copies, kept equal by tests/unit/test_152a_link_readers_bom.py).

    Before: ``link_path`` is the full path of the link (it may not exist). The
            helper is loaded by path from ``MOTOR_LINK_MODULE_PATH``.
    During: loads the helper once (cached on success), then one tolerant read.
            Writes nothing.
    After: ``(data, None)`` for a readable link object; ``(None, reason)`` otherwise,
           with ``reason`` ``"missing"`` or the helper's cause (``decode``, ``json``,
           ``not-a-dict``, ``io``). If the helper itself cannot be loaded the link
           counts as unreadable (``"import: ..."``): fail-closed. Never raises.
    """
    global _motor_link_module
    try:
        if _motor_link_module is None:
            spec = importlib.util.spec_from_file_location(
                "_motor_link_152a_destination_context", MOTOR_LINK_MODULE_PATH
            )
            if spec is None or spec.loader is None:
                raise ImportError(f"cannot load {MOTOR_LINK_MODULE_PATH}")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            _motor_link_module = module
        result = _motor_link_module.read_motor_link(link_path)
        if result.state == _motor_link_module.LINK_OK:
            return result.data, None
        return None, result.reason or "missing"
    except Exception as exc:  # fail-closed: nothing may escape
        return None, f"import: {exc}"


def resolve_motor_link(project_root: Path) -> dict | None:
    """Read and validate motor_destination_link.json.

    Before: project_root/.agent/config/motor_destination_link.json may or
            may not exist.
    During: Reads JSON through ``_read_link`` (WOT-2026-152a): a UTF-8 BOM is
            tolerated; the object must be a dict.
    After: Returns the parsed dict, or None if missing/unreadable/malformed
           (incl. non-UTF-8 or too deeply nested, which used to raise).
    """
    link_path = project_root / LINK_REL
    if not link_path.exists():
        return None
    data, _reason = _read_link(link_path)
    return data


def _resolve_motor_head(
    motor_link: dict, ref: str = "HEAD"
) -> tuple[str | None, str | None]:
    """Resolve the motor's current ref from the link.

    Returns (ref_sha, warn): exactly one is non-None. `warn` is a soft WARN
    string when the motor_root is missing/absent/unresolvable (benign, never
    fatal); `ref_sha` is the resolved ref otherwise. Extracted from
    compute_motor_drift to keep that function under the complexity cap
    (WOT-2026-024j).

    WOT-2026-047j: `ref` defaults to "HEAD" for backward compatibility but
    callers may pass "origin/main" to compare against the published state
    rather than the local checkout.
    """
    motor_root_raw = motor_link.get("motor_root")
    if not motor_root_raw:
        return None, "[WARN] motor drift: link sin motor_root, no se puede calcular"

    motor_root = Path(str(motor_root_raw))
    if not motor_root.is_dir():
        return None, (
            "[WARN] motor drift: motor_root del link no existe en disco, "
            "no se puede calcular"
        )

    head_result = subprocess.run(  # noqa: S603
        ["git", "-C", str(motor_root), "rev-parse", ref],  # noqa: S607
        capture_output=True,
        text=True,
        timeout=10,
    )
    head = head_result.stdout.strip() if head_result.returncode == 0 else ""
    if not head:
        return None, (f"[WARN] motor drift: no se pudo resolver {ref} del motor actual")
    return head, None


def _sha_resolvable(motor_root: str, sha: str) -> bool:
    """True iff `sha` resolves in the motor repo. Guards `rev-list <sha>..HEAD`
    from `fatal: Invalid revision range` on an unresolvable sha (verified by
    probe before this guard existed, WOT-2026-024j)."""
    cat_file = subprocess.run(  # noqa: S603
        ["git", "-C", motor_root, "cat-file", "-t", sha],  # noqa: S607
        capture_output=True,
        text=True,
        timeout=10,
    )
    return cat_file.returncode == 0


def compute_motor_drift(motor_link: dict) -> str | None:
    """Compute a motor staleness SIGNAL (never a gate) from the link.

    Before: motor_link is the parsed motor_destination_link.json dict (may
            or may not have a 'motor_root' / 'motor_sha' key; may be stale
            or hand-edited).
    During: Resolves the motor's origin/main sha (via `git -C <motor_root>
            rev-parse origin/main`) and compares it against the sha pinned
            in the link, following an ordered guard chain so that no
            combination of missing/unresolvable/non-ancestor shas can ever
            raise or leave this function propagating an exception:
              1. motor_sha absent/falsy/"unknown" -> soft WARN, skip.
              2. motor_sha present but not resolvable in the motor repo
                 (`git cat-file -t <sha>` fails) -> soft WARN, skip. This
                 guard exists because `git rev-list --count <bad>..HEAD`
                 raises `fatal: Invalid revision range` for an unresolvable
                 sha -- verified by probe before writing this guard.
              3. motor_sha == origin/main -> up to date, no WARN (None).
              4. motor_sha is a valid ancestor different from origin/main
                 -> WARN with the exact commit count via
                 `git rev-list --count <sha>..origin/main`.

    WOT-2026-047j: compare against `origin/main` (published state) instead
    of HEAD (local checkout). HEAD may include unpushed local commits that
    don't represent what the destination actually consumes. The WARN message
    now names `origin/main` explicitly and includes the consumed motor_sha
    so gate failures can distinguish "stale motor" from "missing mechanism".

    After: Returns a one-line WARN string to print, or None when there is
           nothing to warn about (up to date, or drift could not be
           determined for a benign reason already reported elsewhere).
           NEVER raises: any unexpected failure degrades to a soft WARN
           string instead of propagating. This is a SIGNAL, not a gate --
           callers must never let this function's outcome affect exit code.
    """
    try:
        motor_sha = motor_link.get("motor_sha")

        # Guard 1: motor_sha absent/falsy/"unknown" -> soft WARN, skip.
        if not motor_sha or motor_sha == "unknown":
            return (
                "[WARN] motor drift: link sin motor_sha "
                "(se actualiza en el proximo sync)"
            )

        # WOT-2026-047j: compare against origin/main (published), not HEAD.
        origin_main, origin_warn = _resolve_motor_head(motor_link, ref="origin/main")
        if origin_warn is not None:
            return origin_warn

        motor_root = str(motor_link["motor_root"])
        unresolvable = (
            "[WARN] motor drift: motor_sha del link no resoluble contra el motor actual"
        )

        # Guard 2: motor_sha not resolvable -> soft WARN (protects Guard 4).
        if not _sha_resolvable(motor_root, str(motor_sha)):
            return unresolvable

        # Guard 3: already up to date.
        if str(motor_sha) == origin_main:
            return None

        # Guard 4: valid, different -> count commits behind origin/main.
        count_result = subprocess.run(  # noqa: S603
            [  # noqa: S607
                "git",
                "-C",
                motor_root,
                "rev-list",
                "--count",
                f"{motor_sha}..{origin_main}",
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        count_str = count_result.stdout.strip()
        if count_result.returncode != 0 or not count_str.isdigit():
            return unresolvable

        n = int(count_str)
        if n <= 0:
            return None
        return (
            f"[WARN] motor drift: {n} commits detras de origin/main "
            f"(motor_sha={str(motor_sha)[:12]} consumed, "
            f"origin/main={origin_main[:12]})"
        )
    except Exception:
        # This is a SIGNAL, not a gate: never propagate, never affect exit code.
        return "[WARN] motor drift: no se pudo calcular drift del motor"


CONTRACT_SURFACES = ("prompts/", "skills/", "AGENTS.md", "CLAUDE.md")


def compute_contract_surface_drift(
    motor_root: Path, primary_sha: str, ref: str = "origin/main"
) -> str | None:
    """WARN si el checkout de CONSUMO tiene un CONTRATO distinto del de origin/main.

    Before: `motor_root` es el motor resuelto; `primary_sha` el HEAD del checkout
        principal (detached, solo-consumo). Ninguno se valida aqui.
    During: un unico `git diff --name-only <primary_sha>..origin/main` acotado a
        `CONTRACT_SURFACES`. Read-only, sin fetch: mide lo que hay en disco.
    After: devuelve el WARN nombrando los ficheros divergentes (max 5 y un
        contador), o None si no hay divergencia CONTRACTUAL o si algo falla.
        NUNCA lanza y NUNCA afecta al exit code: es SENAL, no gate -- misma
        politica que `compute_motor_drift` (WOT-2026-024j), y por la misma razon
        (`tests/test_destination_context.py:451` la pinea para el WARN vecino).

    POR QUE POR SUPERFICIE Y NO POR UMBRAL DE COMMITS (WOT-2026-053a): un `N
    commits detras` seria un umbral en MESETA sin barrido, que AGENTS.md prohibe
    -- 1 commit puede cambiar el prompt de cierre y 50 pueden no tocar
    `prompts/`. El discriminante correcto es BINARIO y no exige justificar
    ningun numero: ¿divergio el contrato que esta sesion va a LEER?

    POR QUE EN EL ARRANQUE: la unica barrera previa
    (`prepush_check.run_principal_freshness_check`, WOT-2026-048l) avisa en el
    CIERRE, cuando la sesion ya volo contra el contrato obsoleto. Medido
    2026-08-08: 4 prompts divergian entre checkouts y un batch de 3 tickets
    corrio sin que nadie lo viera. Es la misma leccion que
    `check-suite-freshness`: la informacion solo AHORRA trabajo antes.
    """
    try:
        if not Path(motor_root).is_dir():
            return None
        diff = subprocess.run(  # noqa: S603
            [  # noqa: S607
                "git",
                "-C",
                str(motor_root),
                "diff",
                "--name-only",
                f"{primary_sha}..{ref}",
                "--",
                *CONTRACT_SURFACES,
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if diff.returncode != 0:
            return None
        files = [line.strip() for line in diff.stdout.splitlines() if line.strip()]
        if not files:
            return None
        shown = ", ".join(files[:5])
        more = f" (+{len(files) - 5} mas)" if len(files) > 5 else ""
        return (
            f"[WARN] contract surface drift: el checkout de consumo tiene "
            f"{len(files)} contrato(s) DISTINTOS de origin/main -> {shown}{more}. "
            f"Si citas prompts desde ahi, los estas leyendo STALE. "
            f"Remedio: python scripts/sync_principal.py --apply --fetch"
        )
    except Exception:
        # SIGNAL, not a gate: never propagate, never affect exit code.
        return None


def _contract_surface_warning(motor_link: dict) -> str | None:
    """Resuelve el checkout de consumo desde el link y delega el diff (WOT-2026-053a).

    Before: `motor_link` es el link parseado; puede no tener `motor_root`, o
        apuntar a un motor sin topologia worktree-dev.
    During: resuelve el checkout PRIMARIO reutilizando `_detect_primary` de
        `sync_principal` -- la misma deteccion que ya usa el check de cierre, no
        una segunda heuristica que pueda divergir de aquella. Lee su HEAD y
        delega en `compute_contract_surface_drift`.
    After: devuelve el WARN o None. NUNCA lanza: si no hay topologia de dos
        worktrees (`_detect_primary` -> None, el caso de un clon normal), no hay
        checkout de consumo que pueda estar stale y no hay nada que avisar.
    """
    try:
        motor_root_raw = motor_link.get("motor_root")
        if not motor_root_raw:
            return None
        motor_root = Path(str(motor_root_raw))
        if not motor_root.is_dir():
            return None

        # El script se ejecuta DIRECTO (`python scripts/destination_context.py`),
        # y entonces `scripts` NO es un paquete importable: el import por paquete
        # lanza ModuleNotFoundError y el `except` de abajo lo tragaria en
        # SILENCIO -- el WARN no saldria nunca y nadie lo sabria. Medido con un
        # probe en la ruta productiva, no deducido. Por eso se prueba el import
        # de paquete (valido bajo pytest, donde el rootdir esta en sys.path) y se
        # cae al import por ruta cuando no lo hay.
        try:
            from scripts.sync_principal import _detect_primary
        except ModuleNotFoundError:
            sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
            from scripts.sync_principal import _detect_primary

        primary = _detect_primary(motor_root)
        if primary is None:
            return None

        head = subprocess.run(  # noqa: S603
            ["git", "-C", str(primary), "rev-parse", "HEAD"],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=10,
        )
        if head.returncode != 0 or not head.stdout.strip():
            return None
        return compute_contract_surface_drift(motor_root, head.stdout.strip())
    except Exception:
        # SIGNAL, not a gate: never propagate, never affect exit code.
        return None


def _bare_root_warning(motor_link: dict) -> str | None:
    """Aviso cuando ``motor_root`` es bare, incluso sin drift (WOT-2026-201b).

    Before: `motor_link` es el link parseado; puede no tener `motor_root`, o
        apuntar a una ruta inexistente o no git.
    During: comprueba si `motor_root` es bare (`git -C <motor_root> rev-parse --is-bare-repository` -> "true").
        Si es bare, resuelve HEAD y origin/main. Avisa siempre: con hashes
        resolubles incluye ambos, aunque sean iguales; si no son resolubles,
        avisa con 'no verificable'.
    After: devuelve str de UNA linea con [WARN] o None. NUNCA lanza: cualquier fallo
        degrada a None silencioso. SENAL, no gate.
    """
    try:
        motor_root_raw = motor_link.get("motor_root")
        if not motor_root_raw:
            return None
        motor_root = Path(str(motor_root_raw))
        if not motor_root.is_dir():
            return None

        bare_cmd = subprocess.run(  # noqa: S603
            ["git", "-C", str(motor_root), "rev-parse", "--is-bare-repository"],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=10,
        )
        if bare_cmd.returncode != 0:
            return None
        if bare_cmd.stdout.strip().lower() != "true":
            return None

        head_cmd = subprocess.run(  # noqa: S603
            ["git", "-C", str(motor_root), "rev-parse", "HEAD"],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=10,
        )
        origin_cmd = subprocess.run(  # noqa: S603
            ["git", "-C", str(motor_root), "rev-parse", "origin/main"],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=10,
        )
        head_ok = head_cmd.returncode == 0 and bool(head_cmd.stdout.strip())
        origin_ok = origin_cmd.returncode == 0 and bool(origin_cmd.stdout.strip())

        if not head_ok or not origin_ok:
            return (
                "[WARN] motor_root bare (no verificable): "
                "en una raiz bare git status no funciona; prompts y scripts se leen del worktree propio"
            )

        head_sha = head_cmd.stdout.strip()
        origin_sha = origin_cmd.stdout.strip()

        return (
            f"[WARN] motor_root bare (HEAD={head_sha[:7]}, origin/main={origin_sha[:7]}): "
            "en una raiz bare git status no funciona; prompts y scripts se leen del worktree propio"
        )
    except Exception:
        # SIGNAL, not a gate: never propagate, never affect exit code.
        return None


_SCHEMA_VERSION_RE = re.compile(r"\d+(\.\d+)*")
AGENTS_DOC_REL = ".agent/rules/common/host_install_integration.md"


def _read_agents_object(path: Path) -> tuple[dict | None, str | None]:
    """Lee un agents.json como objeto JSON sin lanzar nunca (WOT-2026-137b).

    Before: `path` puede no existir, ser ilegible, tener BOM, no ser UTF-8, estar
        truncado, anidado en exceso o no ser un objeto.
    During: una sola lectura estricta UTF-8 (sin tolerar BOM: el cargador del motor
        tampoco lo tolera) y `json.loads`.
    After: `(dict, None)` si es un objeto; `(None, causa)` en cualquier otro caso,
        con la causa nombrando el TIPO de fallo y nunca el contenido del fichero.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, "ausente"
    except (OSError, ValueError, RecursionError) as exc:
        return None, f"ilegible ({type(exc).__name__})"
    if not isinstance(data, dict):
        return None, "ilegible (la raiz no es un objeto JSON)"
    return data, None


def _schema_tuple(value: object) -> tuple[int, ...] | None:
    """Convierte un schema_version `N(.N)*` en tupla leyendo el TOKEN COMPLETO.

    Before: `value` es lo que haya en el JSON (cadena, numero, null...).
    During: `fullmatch` de digitos separados por puntos; "1.4abc" o 1.4 (numero JSON) no valen.
    After: tupla de enteros, o None si no es una version bien formada.
    """
    if isinstance(value, str) and _SCHEMA_VERSION_RE.fullmatch(value):
        return tuple(int(part) for part in value.split("."))
    return None


def _schema_is_older(dest: tuple[int, ...], motor: tuple[int, ...]) -> bool:
    """True si `dest` < `motor`, rellenando con ceros (1.4 == 1.4.0, 1.10 > 1.4)."""
    width = max(len(dest), len(motor))
    pad = (0,) * width
    return (dest + pad[: width - len(dest)]) < (motor + pad[: width - len(motor)])


def _field_kind(data: dict, key: str) -> str:
    """Describe POR TIPO (nunca por contenido) por que un campo no es utilizable."""
    if key not in data:
        return "ausente"
    return f"ilegible ({type(data[key]).__name__})"


def _motor_reference_gaps(motor_data: dict) -> list[str]:
    """Causas por las que el agents.json del motor no sirve de referencia (137b ronda 2).

    Before: `motor_data` es el objeto JSON del motor, ya leido.
    During: comprueba schema_version (cadena `N(.N)*`) y role_mapping (objeto con al
        menos un rol). Una referencia inutilizable se leia como "sin deriva".
    After: lista de causas, vacia si la referencia es comparable. Cada causa nombra el
        campo y el tipo del fallo, nunca el contenido del fichero.
    """
    gaps: list[str] = []
    if _schema_tuple(motor_data.get("schema_version")) is None:
        kind = _field_kind(motor_data, "schema_version")
        if isinstance(motor_data.get("schema_version"), str):
            kind = "ilegible (formato invalido)"
        gaps.append("schema_version del motor " + kind)
    mapping = motor_data.get("role_mapping")
    if not isinstance(mapping, dict):
        gaps.append("role_mapping del motor " + _field_kind(motor_data, "role_mapping"))
    elif not mapping:
        gaps.append("role_mapping del motor vacio")
    return gaps


def _agents_drift_problems(
    motor_data: dict, dest_data: dict
) -> tuple[list[str], bool, list[str]]:
    """Compara dos agents.json ya leidos (WOT-2026-137b).

    Before: ambos son objetos JSON.
    During: primero comprueba que la referencia del motor sea comparable (un motor
        con schema_version o role_mapping inutilizables NO es "sin deriva"); despues
        schema_version destino < motor (token completo) y roles del `role_mapping`
        del motor ausentes en el del destino. Cada dimension comparable se evalua
        aunque la otra no lo sea.
    After: `(problemas, schema_mas_antiguo, roles_ausentes)`; vacio si no hay deriva.
    """
    gaps = _motor_reference_gaps(motor_data)
    problems: list[str] = []
    if gaps:
        problems.append("referencia del motor no comparable (" + "; ".join(gaps) + ")")
    dest_raw = dest_data.get("schema_version")
    dest_ver = _schema_tuple(dest_raw)
    motor_ver = _schema_tuple(motor_data.get("schema_version"))
    schema_older = False
    if dest_ver is None:
        problems.append(
            f"schema_version del destino no legible ({str(dest_raw)[:24]!r})"
        )
    elif motor_ver is not None and _schema_is_older(dest_ver, motor_ver):
        schema_older = True
        problems.append(
            f"schema_version destino={dest_raw} "
            f"motor={motor_data.get('schema_version')}"
        )

    def _roles(data: dict) -> set[str]:
        mapping = data.get("role_mapping")
        return {str(k) for k in mapping} if isinstance(mapping, dict) else set()

    missing = sorted(_roles(motor_data) - _roles(dest_data))
    if missing:
        problems.append(
            "roles del motor sin declarar en role_mapping: " + ",".join(missing)
        )
    return problems, schema_older, missing


def compute_agents_drift(project_root: Path, motor_link: dict) -> list[str]:
    """SENAL (nunca gate) de deriva del agents.json del destino frente al del motor.

    WOT-2026-137b (8). Mide dos cosas, ambas leyendo ficheros y sin escribir nada:
    el `schema_version` del destino MENOR que el del motor, y roles que el
    `role_mapping` del motor declara y el del destino no. `reviewer` NO cuenta como
    `revisor` (el cargador lo rechaza: sin alias).

    Before: `project_root` es el destino ya resuelto; `motor_link` el link parseado
        (puede carecer de motor_root o apuntar a un motor sin agents.json).
    During: lee `<motor_root>/.agent/config/agents.json` y el del destino con
        `_read_agents_object`; compara versiones token a token y roles por conjunto.
    After: lista de lineas para imprimir (vacia si no hay deriva): un [WARN] y, si
        hay remedio, un [HINT] con el comando. Si algun fichero no se puede leer, una
        sola linea [WARN] con la causa. NUNCA lanza ni afecta al exit code.
    """
    try:
        motor_root_raw = motor_link.get("motor_root")
        if not motor_root_raw:
            return [
                "[WARN] agents.json drift: link sin motor_root, no se puede comparar"
            ]
        motor_root = Path(str(motor_root_raw))
        motor_data, cause = _read_agents_object(
            motor_root / ".agent" / "config" / "agents.json"
        )
        if motor_data is None:
            return [
                f"[WARN] agents.json drift: el agents.json del motor esta {cause}, "
                "no se puede comparar"
            ]
        dest_data, cause = _read_agents_object(
            project_root / ".agent" / "config" / "agents.json"
        )
        if dest_data is None:
            return [f"[WARN] agents.json drift: config/agents.json del destino {cause}"]

        problems, schema_older, missing = _agents_drift_problems(motor_data, dest_data)
        if not problems:
            return []

        lines = ["[WARN] agents.json drift: " + " | ".join(problems)]
        dest_posix = project_root.as_posix()
        if schema_older:
            lines.append(
                "[HINT] actualiza el schema (revisa el diff con --dry-run y aplica sin el): "
                f'python "{motor_root.as_posix()}/.agent/agents_config.py" --migrate '
                f'--dry-run --project-root "{dest_posix}"'
            )
        if missing:
            lines.append(
                f"[HINT] declara los roles que faltan en {dest_posix}/.agent/config/"
                f"agents.json sin tocar lo ya declarado; procedimiento: {AGENTS_DOC_REL}"
            )
        return lines
    except Exception:
        # SIGNAL, not a gate: never propagate, never affect exit code.
        return [
            "[WARN] agents.json drift: no se pudo calcular la deriva de agents.json"
        ]


def get_git_info(project_root: Path) -> dict | None:
    """Get git status if available.

    Before: project_root/.git may or may not exist; git may not be installed.
    During: Runs git commands to extract branch, HEAD, and working tree status.
            Catches subprocess errors gracefully.
    After: Returns dict with git info, or None if not a git repo, or dict
           with 'error' key if git commands failed.
    """
    if not (project_root / ".git").exists():
        return None

    try:
        branch = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],  # noqa: S607
            capture_output=True,
            text=True,
            cwd=project_root,
            timeout=10,
        ).stdout.strip()

        head_short = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],  # noqa: S607
            capture_output=True,
            text=True,
            cwd=project_root,
            timeout=10,
        ).stdout.strip()

        status = subprocess.run(
            ["git", "status", "--porcelain"],  # noqa: S607
            capture_output=True,
            text=True,
            cwd=project_root,
            timeout=10,
        ).stdout.strip()

        modified: list[str] = []
        if status:
            modified = [
                line[:2].strip() + " " + line[3:]
                for line in status.splitlines()
                if len(line) > 3
            ]

        return {
            "branch": branch or "unknown",
            "head_short": head_short or "unknown",
            "dirty": bool(status),
            "modified_count": len(modified),
            "modified": modified[:20],
        }
    except (subprocess.TimeoutExpired, OSError, subprocess.CalledProcessError):
        return {"error": "git command failed"}


def build_tree(project_root: Path, max_depth: int = 4) -> str:
    """Build a filtered directory tree.

    Before: project_root is a valid directory path.
    During: Walks entries sorted alphabetically (directories first), skipping
            excluded dirs and hidden files (except .agent). Stops at max_depth.
    After: Returns a multi-line string representing the tree.
    """
    lines: list[str] = []

    def _walk(dir_path: Path, depth: int) -> None:
        if depth > max_depth:
            return
        try:
            entries = sorted(
                dir_path.iterdir(),
                key=lambda p: (not p.is_dir(), p.name.lower()),
            )
        except PermissionError:
            return

        for entry in entries:
            if entry.name in EXCLUDED_TREE_DIRS:
                continue
            if entry.relative_to(project_root).as_posix() in EXCLUDED_TREE_RELPATHS:
                continue
            # Skip hidden entries except .agent
            if entry.name.startswith(".") and entry.name != ".agent":
                continue

            indent = "  " * depth
            if entry.is_dir():
                lines.append(f"{indent}{entry.name}/")
                _walk(entry, depth + 1)
            else:
                lines.append(f"{indent}{entry.name}")

    _walk(project_root, 0)
    return "\n".join(lines)


def extract_file_preview(path: Path, max_lines: int = 30) -> str | None:
    """Extract the first max_lines of a text file as a preview.

    Before: path may or may not exist; may not be readable text.
    During: Reads file with UTF-8 encoding; handles errors gracefully.
    After: Returns string with truncated content, or None if unreadable.
    """
    if not path.exists() or not path.is_file():
        return None
    try:
        content = path.read_text(encoding="utf-8")
        lines = content.splitlines()
        preview = "\n".join(lines[:max_lines])
        if len(lines) > max_lines:
            preview += f"\n... ({len(lines) - max_lines} more lines)"
        return preview
    except (OSError, UnicodeDecodeError):
        return None


def _parse_work_plan(wp_path: Path, state: dict) -> None:
    """Parse work_plan.md metadata into state dict."""
    try:
        for line in wp_path.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if s.startswith("- **ID:**"):
                state["ticket_id"] = (
                    s.split("**ID:**", 1)[1].strip().rstrip("*").strip()
                )
            elif s.startswith("- **Title:**"):
                state["ticket_title"] = (
                    s.split("**Title:**", 1)[1].strip().rstrip("*").strip()
                )
            elif s.startswith("- **Priority:**"):
                state["priority"] = (
                    s.split("**Priority:**", 1)[1].strip().rstrip("*").strip()
                )
            elif s.startswith("- **Estado:**"):
                state["estado"] = (
                    s.split("**Estado:**", 1)[1].strip().rstrip("*").strip()
                )
    except OSError:
        pass


def _parse_turn_file(tm_path: Path, state: dict) -> bool:
    """Parse TURN.md role/action into state dict. Returns True if present."""
    try:
        for line in tm_path.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if s.startswith("| **ROL** |"):
                state["role"] = s.split("|")[2].strip().strip("*").strip()
            elif s.startswith("| **Accion** |") or s.startswith("| **Acción** |"):
                state["action"] = s.split("|")[2].strip().rstrip("*").strip()
        return True
    except OSError:
        return False


def _parse_state_file(sm_path: Path) -> tuple[bool, str | None]:
    """Read STATE.md content. Returns (present, content)."""
    try:
        content = sm_path.read_text(encoding="utf-8").strip()
        return True, content
    except OSError:
        return False, None


def get_operational_state(project_root: Path) -> dict:
    """Read canonical collaboration state from the project.

    Before: .agent/collaboration/ may or may not exist.
    During: Reads work_plan.md, STATE.md, TURN.md and lists PLAN_/AUDIT_ files.
    After: Returns dict with parsed metadata (id, title, estado, priority)
           and presence indicators for STATE.md, TURN.md, plans, audits.
    """
    collab_dir = project_root / ".agent" / "collaboration"
    state: dict = {}

    # Parse work_plan.md
    wp = collab_dir / "work_plan.md"
    if wp.exists():
        _parse_work_plan(wp, state)

    # Parse STATE.md
    sm = collab_dir / "STATE.md"
    present, content = _parse_state_file(sm) if sm.exists() else (False, None)
    state["state_md_present"] = present
    if content:
        state["state_md_content"] = content

    # Parse TURN.md
    tm = collab_dir / "TURN.md"
    state["turn_md_present"] = _parse_turn_file(tm, state) if tm.exists() else False

    # List active plans and audits
    plans = sorted(collab_dir.glob("PLAN_*.md"))
    if plans:
        state["active_plans"] = [p.name for p in plans]
    audits = sorted(collab_dir.glob("AUDIT_*.md"))
    if audits:
        state["active_audits"] = [a.name for a in audits]

    blocked = _latest_handoff_blocked(project_root)
    if blocked:
        state["handoff_blocked"] = blocked

    return state


def _latest_handoff_blocked(project_root: Path) -> dict | None:
    """Summarize the latest HANDOFF_BLOCKED event from the bus, with status.

    A bare "there is a HANDOFF_BLOCKED" hint would mislead: the blockage may
    already be resolved by later activity. The summary therefore reports
    whether any later event for the same ticket supersedes it
    (status: unresolved / resolved_by_<EVENT_TYPE>).
    Returns None when the bus is missing or has no HANDOFF_BLOCKED events.
    """
    events_path = project_root / ".agent" / "runtime" / "events" / "events.jsonl"
    if not events_path.exists():
        return None
    try:
        lines = events_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None

    blocked: dict | None = None
    resolved_by: str | None = None
    for raw in lines:
        raw = raw.strip()
        if not raw:
            continue
        try:
            event = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        etype = event.get("event_type", "")
        if etype == "HANDOFF_BLOCKED":
            blocked = event
            resolved_by = None  # later blockage resets resolution tracking
        elif blocked is not None and event.get("ticket_id") == blocked.get("ticket_id"):
            # Any later lifecycle event for the same ticket supersedes the block
            resolved_by = etype

    if blocked is None:
        return None
    payload = (
        blocked.get("payload", {}) if isinstance(blocked.get("payload"), dict) else {}
    )
    return {
        "ticket_id": blocked.get("ticket_id", "unknown"),
        "sequence": blocked.get("sequence_number", "?"),
        "reason": str(payload.get("reason", payload.get("detail", "unspecified")))[
            :160
        ],
        "status": f"resolved_by_{resolved_by}" if resolved_by else "unresolved",
    }


def build_map(project_root: Path, max_bytes: int) -> str:  # noqa: C901
    """Build the full destination_map.md content with truncation.

    Before: project_root is a valid directory with optional .agent/ subtree.
            max_bytes > 0.
    During: Constructs six sections in memory, then serialises in priority
            order: identity (P1), operational (P1), git (P2), manifests (P3),
            tree (P4), graphify (P5). If total exceeds max_bytes, lower-priority
            sections are truncated or dropped.
    After: Returns markdown string that never exceeds max_bytes. Identity and
           operational state are always preserved.
    """
    sections: dict[str, str] = {}

    motor_link = resolve_motor_link(project_root)
    drift_warning = compute_motor_drift(motor_link) if motor_link else None
    try:
        motor_root_raw = motor_link.get("motor_root") if motor_link else None
        motor_root = (
            Path(str(motor_root_raw))
            if motor_root_raw
            else project_root / "__unresolvable_motor_root__"
        )
        adoption_state = classify_destination_adoption(
            project_root, motor_root, drift_warning=drift_warning
        )
    except Exception:
        # SessionStart must continue even if a future classifier regression
        # escapes its own fail-closed boundary.
        adoption_state = "INDETERMINADO"

    sections["destination_state"] = (
        f"# Destination Context Map\n\n## DESTINO_ESTADO\n- {adoption_state}\n"
    )

    # ---- Section 1: Identity & Topology (PROTECTED) ----
    identity_lines: list[str] = [
        "## Identity & Topology",
        # PII-safe (WOT-2026-016p): folder names only. Absolute paths in this
        # regenerable projection leaked into destination git history (N7).
        f"- **Destination root:** `{project_root.resolve().name}`",
    ]

    if motor_link:
        _motor_root_raw = str(motor_link.get("motor_root", "") or "")
        _motor_root_name = Path(_motor_root_raw).name if _motor_root_raw else "unknown"
        identity_lines.append(f"- **Motor root:** `{_motor_root_name}`")
        identity_lines.append("- **Mode:** destination-hosted")
        identity_lines.append(
            f"- **Motor version:** {motor_link.get('motor_version', 'unknown')}"
        )
        identity_lines.append(
            f"- **Destination ID:** {motor_link.get('destination_id', 'unknown')}"
        )
        tp = motor_link.get("ticket_prefix")
        if tp:
            identity_lines.append(f"- **Ticket prefix:** {tp}")
        identity_lines.append("- **Motor link:** valid")

        if drift_warning:
            identity_lines.append(f"- **Motor drift:** {drift_warning}")
    else:
        identity_lines.append(
            "- **Motor root:** not resolvable (link missing or invalid)"
        )
        identity_lines.append("- **Mode:** standalone")
        identity_lines.append("- **Motor link:** absent")

    sections["identity"] = "\n".join(identity_lines) + "\n"

    # ---- Section 2: Operational State (PROTECTED) ----
    op_state = get_operational_state(project_root)
    op_lines: list[str] = [
        "",
        "## Operational State",
    ]
    if op_state.get("ticket_id"):
        op_lines.append(f"- **Active Ticket:** {op_state['ticket_id']}")
        if op_state.get("ticket_title"):
            op_lines.append(f"- **Title:** {op_state['ticket_title']}")
        if op_state.get("estado"):
            op_lines.append(f"- **Estado:** {op_state['estado']}")
        if op_state.get("priority"):
            op_lines.append(f"- **Priority:** {op_state['priority']}")
    else:
        op_lines.append("- **Active Ticket:** none")

    op_lines.append(
        f"- **STATE.md:** {'present' if op_state.get('state_md_present') else 'absent'}"
    )
    op_lines.append(
        f"- **TURN.md:** {'present' if op_state.get('turn_md_present') else 'absent'}"
    )

    if op_state.get("role"):
        op_lines.append(f"- **Current role:** {op_state['role']}")
    if op_state.get("action"):
        op_lines.append(f"- **Current action:** {op_state['action']}")
    if op_state.get("active_plans"):
        op_lines.append(f"- **Active plans:** {', '.join(op_state['active_plans'])}")
    if op_state.get("active_audits"):
        op_lines.append(f"- **Active audits:** {', '.join(op_state['active_audits'])}")
    blocked = op_state.get("handoff_blocked")
    if blocked:
        op_lines.append(
            f"- **Latest HANDOFF_BLOCKED:** ticket={blocked['ticket_id']}, "
            f"seq={blocked['sequence']}, reason={blocked['reason']}, "
            f"status={blocked['status']}"
        )

    # Include STATE.md raw content if present
    state_content = op_state.get("state_md_content")
    if state_content:
        op_lines.append("")
        op_lines.append("```")
        op_lines.append(state_content)
        op_lines.append("```")

    sections["operational"] = "\n".join(op_lines) + "\n"

    # ---- Section 3: Git State (best effort / truncatable after P1) ----
    git_info = get_git_info(project_root)
    git_lines: list[str] = [
        "",
        "## Git State",
    ]
    if git_info is None:
        git_lines.append(
            "- **Status:** NOT A GIT REPOSITORY - the motor evidence chain "
            "(implementation evidence, scope gate, checkpoints, prepush) "
            "CANNOT operate. Builder handoffs will fail with "
            "implementation_evidence_failed. Fix: git init + initial commit "
            "with a security-reviewed .gitignore before launching tickets."
        )
    elif "error" in git_info:
        git_lines.append(
            "- **Status:** error reading git state (git unavailable or timeout)"
        )
    else:
        git_lines.append(f"- **Branch:** {git_info['branch']}")
        git_lines.append(f"- **HEAD:** {git_info['head_short']}")
        git_lines.append(
            f"- **Working tree:** {'dirty' if git_info['dirty'] else 'clean'}"
        )
        if git_info.get("modified"):
            git_lines.append(
                f"- **Modified files ({git_info['modified_count']} total, showing first 20):**"
            )
            git_lines.extend(f"  - {mf}" for mf in git_info["modified"][:20])

    sections["git"] = "\n".join(git_lines) + "\n"

    # ---- Section 4: Contracts & Manifests (truncatable) ----
    manifest_lines: list[str] = [
        "",
        "## Contracts & Manifests",
    ]
    for name in KEY_DOCUMENTS + KEY_CONFIGS:
        path = project_root / name
        preview = extract_file_preview(path)
        if preview:
            manifest_lines.append(f"\n### {name}")
            manifest_lines.append("```")
            manifest_lines.append(preview)
            manifest_lines.append("```")

    sections["manifests"] = "\n".join(manifest_lines) + "\n"

    # ---- Section 5: Repository Structure (truncatable) ----
    tree_lines: list[str] = [
        "",
        "## Repository Structure",
    ]
    tree = build_tree(project_root)
    if tree:
        tree_lines.append("```")
        tree_lines.append(tree)
        tree_lines.append("```")
    else:
        tree_lines.append("(empty or unreadable)")

    sections["tree"] = "\n".join(tree_lines) + "\n"

    # ---- Section 6: Graphify Summary (truncatable, optional) ----
    graphify_dir = project_root / "graphify-out"
    graph_lines: list[str] = []
    if graphify_dir.exists():
        graph_lines.append("")
        graph_lines.append("## Graphify Summary")
        report = graphify_dir / "GRAPH_REPORT.md"
        if report.exists():
            preview = extract_file_preview(report, max_lines=20)
            if preview:
                graph_lines.append("```")
                graph_lines.append(preview)
                graph_lines.append("```")
        else:
            graph_lines.append("(graphify-out/ exists but no GRAPH_REPORT.md found)")

    sections["graphify"] = "\n".join(graph_lines) + "\n" if graph_lines else ""

    # ---- Assemble with priority-based truncation ----
    protected = (
        sections["destination_state"] + sections["identity"] + sections["operational"]
    )
    protected_bytes = len(protected.encode("utf-8"))

    if protected_bytes > max_bytes:
        # Extreme case: identity + operational alone exceed budget
        result = protected.encode("utf-8")[:max_bytes].decode("utf-8", errors="replace")
        return result

    truncation_note = "\n\n*(map truncated to fit byte budget)*\n"
    reserve = len(truncation_note.encode("utf-8"))
    remaining = max_bytes - protected_bytes
    result = protected

    # Priority order: git -> manifests -> tree -> graphify
    for section_key in ["git", "manifests", "tree", "graphify"]:
        content = sections.get(section_key, "")
        if not content:
            continue
        section_bytes = len(content.encode("utf-8"))
        if section_bytes + reserve <= remaining:
            result += content
            remaining -= section_bytes
        else:
            # Reserve space for the truncation note; fit what we can
            max_section_bytes = max(0, remaining - reserve)
            if max_section_bytes > 0:
                encoded = content.encode("utf-8")
                truncated = encoded[:max_section_bytes].decode(
                    "utf-8", errors="replace"
                )
                result += truncated
                if not truncated.endswith("\n"):
                    result += "\n"
            result += truncation_note
            break

    # Hard safety trim: ensure result never exceeds max_bytes
    result_bytes = result.encode("utf-8")
    if len(result_bytes) > max_bytes:
        result = result_bytes[:max_bytes].decode("utf-8", errors="replace")

    return result


def _write_map(context_dir: Path, content: str) -> Path:
    """Write the map file and return its path.

    Before: context_dir path may or may not exist.
    During: Creates parent directories; writes content with UTF-8.
            Uses write-if-changed: skips write when content is identical,
            preventing unnecessary tree dirtiness (WOT-2026-068f).
    After: Returns the path to the written file.
    """
    context_dir.mkdir(parents=True, exist_ok=True)
    map_path = context_dir / DESTINATION_MAP_NAME
    if map_path.exists():
        existing = map_path.read_text(encoding="utf-8")
        if existing == content:
            return map_path
    map_path.write_text(content, encoding="utf-8")
    return map_path


def _print_summary(
    project_root: Path, link: dict, map_path: Path, content: str
) -> None:
    """Print a compact summary for the agent reading stdout."""
    actual_bytes = len(content.encode("utf-8"))
    print(f"[OK] Destination map generated: {map_path}")
    print(f"[OK] Size: {actual_bytes} bytes")
    print("")
    print("--- Destination Context Summary ---")
    print(f"Project: {project_root.name}")
    print(f"Motor:   {link.get('motor_root', 'unknown')}")
    print("Mode:    destination-hosted")

    drift_warning = compute_motor_drift(link)
    if drift_warning:
        print(drift_warning)

    # WOT-2026-053a: el drift que IMPORTA no es "cuantos commits", es "¿el
    # contrato que voy a LEER difiere del de origin/main?". Se avisa AQUI, en el
    # arranque, porque la barrera hermana (prepush_check.run_principal_freshness_
    # check, WOT-2026-048l) avisa en el CIERRE -- cuando la sesion ya volo contra
    # el contrato obsoleto (medido 2026-08-08: 4 prompts divergentes, un batch de
    # 3 tickets). SENAL, nunca gate: no toca el exit code.
    surface_warning = _contract_surface_warning(link)
    if surface_warning:
        print(surface_warning)

    bare_warning = _bare_root_warning(link)
    if bare_warning:
        print(bare_warning)

    # WOT-2026-137b (8): deriva del agents.json del destino (schema y roles del motor).
    # SENAL en stdout, nunca en destination_map.md (no ensucia el arbol del destino) y
    # nunca gate: no toca el exit code.
    for agents_line in compute_agents_drift(project_root, link):
        print(agents_line)

    collab = project_root / ".agent" / "collaboration"
    wp = collab / "work_plan.md"
    if wp.exists():
        try:
            for line in wp.read_text(encoding="utf-8").splitlines():
                s = line.strip()
                if s.startswith("- **ID:**"):
                    tid = s.split("**ID:**", 1)[1].strip().rstrip("*").strip()
                    print(f"Ticket:  {tid}")
                elif s.startswith("- **Title:**"):
                    title = s.split("**Title:**", 1)[1].strip().rstrip("*").strip()
                    print(f"Title:   {title}")
        except OSError:
            pass

    print("")
    print("Continue with: rg, read, or open your target files under the project root.")
    print(f"Full map at: {map_path}")


def main(argv: list[str] | None = None) -> int:
    """Entry point for destination_context.py.

    Before: Python 3.10+; argv may be None (uses sys.argv).
    During: Parses arguments, validates project-root, resolves motor link,
            builds and writes the map, prints summary.
    After: Returns 0 on success, 1 on error.
    """
    parser = argparse.ArgumentParser(
        description="Generate a compact context map of a destination project.",
    )
    parser.add_argument(
        "--bootstrap",
        action="store_true",
        required=True,
        help="Generate the destination context map",
    )
    parser.add_argument(
        "--no-heal",
        action="store_true",
        help=(
            "No-op hoy: la clasificacion de Fase A (DESTINO_ESTADO) ya es de "
            "solo lectura sin este flag (classify_destination_adoption no "
            "escribe ni ejecuta nada). Reservado para un futuro camino de "
            "curacion que aun no existe; se acepta por paridad con --no-heal "
            "de agent_controller.py --validate y para no romper invocaciones "
            "existentes. Las escrituras normales del mapa y de --session-type "
            "se conservan siempre, con o sin este flag."
        ),
    )
    parser.add_argument(
        "--project-root",
        type=str,
        default=".",
        help="Path to the destination project root (default: current directory)",
    )
    parser.add_argument(
        "--max-bytes",
        type=int,
        default=DEFAULT_MAX_BYTES,
        help=f"Maximum size of the map in bytes (default: {DEFAULT_MAX_BYTES})",
    )
    parser.add_argument(
        "--session-type",
        type=str,
        choices=None,
        default=None,
        help=(
            "WOT-2026-040z: declara el tipo de sesion "
            "(diseno|desarrollo|orquestacion) y escribe "
            ".agent/runtime/session/session_type.json con rastro "
            "(declared_at/declared_by). SIN este flag NO se escribe fichero y "
            "el guard de push da WARN (sesiones legacy). EXPLICITO por "
            "decision de diseno: el tipo nunca se adivina."
        ),
    )

    args = parser.parse_args(argv)
    # No-op by design (see --no-heal help): classify_destination_adoption is
    # already read-only with or without this flag. Reading it keeps
    # compatibility with older Namespace fixtures that pass it explicitly.
    _no_heal = getattr(args, "no_heal", False)

    if not args.bootstrap:
        print("Error: --bootstrap is required", file=sys.stderr)
        return 1

    if args.max_bytes < 256:
        print("Error: --max-bytes must be at least 256", file=sys.stderr)
        return 1

    project_root = Path(args.project_root).resolve()
    if not project_root.is_dir():
        print(f"Error: project root does not exist: {project_root}", file=sys.stderr)
        return 1

    # Read the link before building the map, but do not abort: the map is the
    # cold-start artifact that must expose NO_INSTALADO for a missing/invalid
    # link. A readable but contradictory link is classified by build_map as
    # INDETERMINADO and continues through the normal output path.
    link = resolve_motor_link(project_root)
    if link is None:
        rel = LINK_REL.as_posix()
        print(
            f"Error: {rel} not found or invalid at {project_root / LINK_REL}",
            file=sys.stderr,
        )
        print(
            "Run install_agent_system.py --install or --sync first to create the link.",
            file=sys.stderr,
        )

    # Build the map
    content = build_map(project_root, max_bytes=args.max_bytes)

    # WOT-2026-040z: declaracion EXPLICITA del tipo de sesion (decision de la
    # orquestadora del vuelo 20261024). Solo se escribe con --session-type;
    # redeclarar SOBREESCRIBE dejando nuevo rastro declared_at/declared_by.
    if args.session_type is not None:
        session_type = args.session_type.strip().lower()
        if session_type not in ("diseno", "desarrollo", "orquestacion"):
            print(
                f"Error: --session-type invalido: {args.session_type!r} "
                "(valores: diseno|desarrollo|orquestacion)",
                file=sys.stderr,
            )
            return 1
        session_dir = project_root / ".agent" / "runtime" / "session"
        session_dir.mkdir(parents=True, exist_ok=True)
        session_file = session_dir / "session_type.json"
        payload = {
            "tipo": session_type,
            "declared_at": datetime.now(timezone.utc).isoformat(),
            "declared_by": (
                "destination_context.py --bootstrap --session-type " + session_type
            ),
        }
        session_file.write_text(
            json.dumps(payload, ensure_ascii=True, indent=1) + "\n",
            encoding="utf-8",
        )
        print(
            f"[destination-context] session_type declarado: {session_type} "
            f"-> {session_file}"
        )

    # Write to .agent/context/destination_map.md
    context_dir = project_root / CONTEXT_DIR_REL
    map_path = _write_map(context_dir, content)

    _print_summary(project_root, link or {}, map_path, content)
    # Preserve the legacy non-zero signal for an absent/unreadable link while
    # guaranteeing that the state map has already been emitted.
    return 1 if link is None else 0


if __name__ == "__main__":
    sys.exit(main())
