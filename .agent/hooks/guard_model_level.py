#!/usr/bin/env python3
"""PreToolUse gate for model dispatches (WOT-2026-221f).

Before: receive one of the project dispatch payloads and its project root.
During: validate the payload, registry, table authorization, and model policy;
without a flight, reject unregistered models and missing destinations, allow a
configure query without ``modelSelection``, and consult user authorization for
high strict-family levels.
After: return 0 for an accepted or unverified dispatch, otherwise return 2.

The guard reads ``agents.json`` and the flight alta from the root resolved from
its own cwd; flight CO/IM/TR sessions launch from motor worktrees, never from
the destination repository. l-05 gaps deliberately left outside this hook are
CLI lenses (``ensemble_dispatch.py``, which has its own level gate) and Codex
mother sessions, whose Claude hook support is not verified.
"""

from __future__ import annotations

import datetime as _datetime
import importlib.util
import json
import os
import re
import sys
from pathlib import Path


EXPECTED_MATCHERS = {
    "mcp__t3-code__delegate_task",
    "mcp__t3-code__t3_thread_launch",
    "mcp__t3-code__t3_thread_configure",
}
STRICT_FAMILIES = {"nan", "opencode", "opencode-go"}
LEVEL_ORDER = {"base": 0, "medio": 1, "alto": 2, "premium": 3}
UUID36_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
CELL_HEADER_RE = re.compile(
    r"(?m)^CELDA\s+puesto=(?P<puesto>[^\s]+)\s+"
    r"familia_autor=(?P<familia>[^\s]+)"
    r"(?:\s+celda=(?P<celda>im|tr))?"
    r"(?:\s+revisor=(?P<revisor>[^\s]+))?"
    r"(?:\s+autor=(?P<autor>[^\s]+))?"
    r"(?:\s+orden=(?P<orden>[^\s]+))?\s*$"
)
PUESTO_CONSULTA = "bucle_consulta"
PUESTO_CO_DESTINO = "co_destino"
COORDINADORAS = frozenset({"co", "supervisora", PUESTO_CO_DESTINO})
DESTINOS_EQUIPO_RELPATH = Path(".agent") / "config" / "destinos_con_equipo.json"
TABLA_DESTINOS = "modelos_en_destinos"
PREMIUM_NOTE = " (premium: solo con orden del usuario)"
CONSULTA_LINE_RE = re.compile(rf"(?m)^\s*CELDA\s+puesto={PUESTO_CONSULTA}\b")
CONSULTA_HEADER = (
    f"CELDA puesto={PUESTO_CONSULTA} familia_autor=<familia> "
    "[autor=<modelo>] orden=<messageId del usuario>"
)
CONSULTA_HINT = (
    " Si es un bucle de consulta que ha pedido el usuario, usa la cabecera "
    f'"{CONSULTA_HEADER}".'
)
VALID_RECEIPT_REASONS = {"sin_cupo", "caida", "gate", "familia_autor"}
RECEIPT_EXPIRY_SECONDS = 7200
# Kept identical to check_cell_conformance.ALTA_ACCOUNT_POSTS: an alta role is
# the mother session: reviewer in IM and triador in TR.
ALTA_ACCOUNT_POSTS = {
    "orquestadora": "co",
    "supervisora": "supervisora",
    "implantacion": "im.revisor",
    "triaje": "tr.triador",
}
REVIEWER_POSTS_REQUIRING_AUTHOR = {
    "im.revisor",
    "tr.revisor",
    "lentes_p34",
    "bucle_retro",
    PUESTO_CONSULTA,
}
# Copia de resolver_asignacion.PUESTOS_RETIRADOS; una prueba las compara.
RETIRED_POSTS = {
    "im.v1": (
        "im.v1 esta retirado: el diff previo al commit lo revisa im.revisor, "
        "y una lente se lanza con puesto=lentes_p34"
    ),
    "lente_de_cierre": (
        "lente_de_cierre esta retirado: una lente se lanza con puesto=lentes_p34"
    ),
}
NON_REVIEWER_POSTS = {
    "co",
    PUESTO_CO_DESTINO,
    "co_subagentes",
    "supervisora",
    "im.builder",
    "im.subagentes",
    "tr.triador",
    "tr.escritor",
    "tr.subagentes",
    "analisis",
}


def _root_from_cwd() -> Path:
    """Resolve the nearest project root.

    Before: start at the current directory and its parents.
    During: choose the first directory containing the project marker.
    After: return a usable root even when no marker exists.
    """
    current = Path.cwd().resolve()
    for candidate in (current, *current.parents):
        if (candidate / ".claude").is_dir():
            return candidate
    return current


def _read_gitdir_pointer(git_marker: Path, anchor: Path, require_prefix: bool = True):
    """Fallback copy of guard_paths._read_gitdir_pointer for cold fixtures."""
    try:
        target = next(
            line.strip()
            for line in git_marker.read_text(encoding="utf-8").splitlines()
            if line.strip()
        )
        if require_prefix:
            if not target.startswith("gitdir: "):
                return None
            target = target[len("gitdir: ") :].strip()
        elif target.startswith("gitdir:"):
            return None
        candidate = Path(target)
        return (candidate if candidate.is_absolute() else anchor / candidate).resolve()
    except (OSError, UnicodeError, ValueError, StopIteration):
        return None


def _resolve_git_common_dir(root: Path) -> Path | None:
    """Use guard_paths' canonical worktree/common-gitdir resolution."""
    helper_path = root / ".agent" / "hooks" / "guard_paths.py"
    if helper_path.is_file():
        try:
            spec = importlib.util.spec_from_file_location(
                "guard_paths_topology", helper_path
            )
            if spec and spec.loader:
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                return module._resolve_git_common_dir(root)
        except (OSError, ImportError, AttributeError, TypeError, ValueError):
            pass
    marker = root / ".git"
    if marker.is_dir():
        try:
            return marker.resolve()
        except (OSError, ValueError):
            return None
    if marker.is_file():
        gd = _read_gitdir_pointer(marker, root)
        if gd is not None and gd.parent.name == "worktrees":
            return gd.parent.parent
    return None


def _paired_destination(principal: Path) -> Path | None:
    """Resolve D through bus.paired_destination from the principal checkout."""
    module_path = principal / "bus" / "paired_destination.py"
    if not module_path.is_file():
        return None
    try:
        spec = importlib.util.spec_from_file_location(
            "paired_destination_topology", module_path
        )
        if spec and spec.loader:
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module.resolve_paired_destination(principal)
    except (OSError, ImportError, AttributeError, TypeError, ValueError):
        return None
    return None


def _own_branch(root: Path) -> str | None:
    """Read this checkout's branch from its own gitdir, without git commands."""
    marker = root / ".git"
    if marker.is_file():
        gitdir = _read_gitdir_pointer(marker, root)
    elif marker.is_dir():
        gitdir = marker
    else:
        return None
    if gitdir is None:
        return None
    try:
        head = gitdir.joinpath("HEAD").read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return None
    match = re.fullmatch(r"ref:\s+refs/heads/(.+)", head)
    return match.group(1) if match else None


def _flight_from_root(root: Path, *, honor_flight_dir_env: bool = True) -> Path | None:
    """Find the canonical flight directory through the worktree topology.

    The worktree branch selects a flight in the paired destination; IM/TR
    worktrees without ``flight/`` branches select the unique flight whose
    registry records their worktree. This follows guard_paths' gitdir helpers
    and paired_destination, without subprocess or git commands. Callers that
    authorize writes can disable the ``FLIGHT_DIR`` test/model-level shortcut
    so their decision is always based on the real topology (WOT-2026-531).
    """
    if honor_flight_dir_env:
        raw = os.environ.get("FLIGHT_DIR", "").strip()
        if raw:
            candidate = Path(raw).resolve()
            return candidate if candidate.is_dir() else None
    common = _resolve_git_common_dir(root)
    branch = _own_branch(root)
    if branch is None or common is None:
        return None
    try:
        flight_id = branch if branch.startswith("flight/") else None
        principal = common.parent.resolve()
        destination = _paired_destination(principal)
        if destination is None:
            return None
        flight_root = destination / ".agent" / "runtime" / "flight"
        if flight_id:
            candidate = flight_root / flight_id.removeprefix("flight/")
            return candidate if (candidate / "flight_roster.json").is_file() else None
        candidates = [
            roster.parent.resolve()
            for roster in flight_root.glob("*/flight_roster.json")
            if roster.is_file() and _is_registered_flight_worktree(roster.parent, root)
        ]
        return candidates[0] if len(candidates) == 1 else None
    except (OSError, UnicodeError, RuntimeError, ValueError):
        return None


def _effective_motor_root(root: Path) -> Path:
    """WOT-2026-531 C-3: resolve the motor root when ``root`` is the destino.

    Before: ``root`` is whatever ``_root_from_cwd`` returned; it may be a
    motor worktree (no link of its own) or the destino D (carries
    ``motor_destination_link.json``).
    During: when ``root`` has no such link, or it cannot be read, returns
    ``root`` unchanged -- ONLY substitute when the candidate actually
    resolves a flight, so a motor worktree cwd (today's only live case) is
    never touched and an unreadable/stale link on D never invents a vuelo.
    Tries ``motor_checkout`` first, then ``motor_root`` (same preference
    order as the link's own fields), accepting the first existing directory
    for which ``_flight_from_root`` finds a flight.
    After: returns the resolved motor path, or ``root`` itself when no link,
    no candidate directory exists, or no candidate resolves a flight --
    fail-closed, never raises.
    """
    link = root / ".agent" / "config" / "motor_destination_link.json"
    if not link.is_file():
        return root
    try:
        data = json.loads(link.read_bytes().decode("utf-8-sig"))
    except (OSError, ValueError, RecursionError):
        return root
    if not isinstance(data, dict):
        return root
    for key in ("motor_checkout", "motor_root"):
        value = data.get(key)
        if not isinstance(value, str) or not value.strip():
            continue
        try:
            candidate = Path(value).resolve()
        except (OSError, ValueError):
            continue
        if candidate.is_dir() and _flight_from_root(candidate) is not None:
            return candidate
    return root


def _inactive(reason: str) -> int:
    """Report that the hook cannot verify the dispatch.

    Before: receive a diagnostic describing the unavailable verification path.
    During: emit the diagnostic through both hook output channels.
    After: return the fail-closed inactive status used by the project shim.
    """
    message = f"HOOK INACTIVE: {reason}"
    print(json.dumps({"additionalContext": message}))
    print(message, file=sys.stderr)
    return 2


def _reject(reason: str) -> int:
    """Reject a dispatch that violates the model policy.

    Before: receive the policy reason that caused rejection.
    During: emit a retry instruction without trusting caller-supplied metadata.
    After: return the hook rejection status.
    """
    instruction = (
        "Revalida con una asignacion autorizada y repite el dispatch; "
        "el hook no verifica el almacen de mensajes."
    )
    message = f"nivel-no-autorizado: {reason}. {instruction}"
    print(json.dumps({"additionalContext": message}))
    print(message, file=sys.stderr)
    return 2


def _carpetas_freno(
    puesto: str, tool_input: object, flight: Path, root: Path
) -> str | None:
    """Ask the shared worktree cap whether a new flight launch is allowed.

    Before: receive a flight launch with a valid cell header.
    During: count linked worktrees without git through ``tope_carpetas``.
    After: return the refusal reason or ``None``; errors propagate and close.
    """
    common = _resolve_git_common_dir(root)
    if common is None:
        return None
    path = Path(__file__).resolve().parents[2] / "scripts/flight/tope_carpetas.py"
    spec = importlib.util.spec_from_file_location("guard_tope_carpetas", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.freno(puesto, tool_input, flight, common)


def _reject_cell(
    reason: str, puesto: str, failed_model: str, root: Path, flight: Path
) -> int:
    """Reject a flight-cell dispatch and show the exact probe remedy."""
    instruction = (
        f"Produce el recibo con: python {root / 'scripts' / 'flight' / 'resolver_asignacion.py'} recibo "
        f"--puesto {puesto} --candidato {failed_model} "
        "--motivo <sin_cupo|caida|gate|familia_autor> --rc <rc-sonda> "
        f"--evidencia <ruta-evidencia> --constancia {flight / 'reserve-receipts.jsonl'} --json"
    )
    message = (
        f"nivel-no-autorizado: {reason}. {instruction}\n"
        "Nota: --rc es el rc de la verificacion del candidato que autorizas, "
        "no del candidato que fallo." + CONSULTA_HINT
    )
    print(json.dumps({"additionalContext": message}))
    print(message, file=sys.stderr)
    return 2


def _reject_cell_metadata(reason: str, tool_name: str) -> int:
    """Reject missing cell metadata with a copyable header line."""
    field = {
        "mcp__t3-code__delegate_task": "task",
        "mcp__t3-code__t3_thread_launch": "message/title",
    }.get(tool_name, "message/task/title")
    message = (
        f"nivel-no-autorizado: {reason}. Añade a {field}: "
        '"CELDA puesto=<tu-puesto> familia_autor=<tu-familia>"'
    )
    print(json.dumps({"additionalContext": message}))
    print(message, file=sys.stderr)
    return 2


def _reject_cell_without_receipt(reason: str, puesto: str, failed_model: str) -> int:
    """Reject unverifiable P34 metadata without suggesting a reserve receipt."""
    message = f"nivel-no-autorizado: {reason} para {puesto} ({failed_model})."
    print(json.dumps({"additionalContext": message}))
    print(message, file=sys.stderr)
    return 2


def _settings_active(root: Path, tool_name: str) -> bool:
    """Check the exact project hook matcher for the received tool.

    Before: receive a project root and one recognized matcher name.
    During: inspect only the matching PreToolUse group and its commands.
    After: return whether that exact matcher invokes this guard.
    """
    try:
        data = json.loads(
            (root / ".claude" / "settings.json").read_text(encoding="utf-8")
        )
        groups = (data.get("hooks") or {}).get("PreToolUse", [])
        if not isinstance(groups, list):
            return False
        for group in groups:
            if not isinstance(group, dict) or group.get("matcher") != tool_name:
                continue
            hooks = group.get("hooks", [])
            if not isinstance(hooks, list):
                continue
            if any(
                isinstance(hook, dict)
                and "guard_model_level.py" in str(hook.get("command", ""))
                for hook in hooks
            ):
                return True
    except (OSError, UnicodeError, json.JSONDecodeError, AttributeError, TypeError):
        return False
    return False


def family(model: str) -> str:
    """Return the normalized model family prefix.

    Before: receive a non-empty model string.
    During: strip surrounding whitespace and split at the first slash.
    After: return the case-folded family token.
    """
    return model.strip().split("/", 1)[0].casefold()


def _semantic_family(
    root: Path, backend_keys: dict, model: str, provider
) -> str | None:
    """Resolve the model family through check_loop_execution.model_family."""
    provider_name = provider.split("_", 1)[0] if isinstance(provider, str) else None
    candidates = [
        entry
        for entry in backend_keys.values()
        if isinstance(entry, dict)
        and entry.get("status") == "active"
        and entry.get("model") == model
        and (provider_name is None or entry.get("backend") == provider_name)
    ]
    if not candidates:
        candidates = [
            entry
            for entry in backend_keys.values()
            if isinstance(entry, dict)
            and entry.get("status") == "active"
            and entry.get("model") == model
        ]
    module_path = root / "scripts" / "check_loop_execution.py"
    resolver = None
    if module_path.is_file():
        try:
            spec = importlib.util.spec_from_file_location(
                "guard_family_resolver", module_path
            )
            if spec and spec.loader:
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                resolver = module.model_family
        except (OSError, ImportError, AttributeError, TypeError, ValueError):
            resolver = None
    for entry in candidates:
        backend = entry.get("backend")
        try:
            if resolver is not None:
                resolved = resolver(backend, model)
                if isinstance(resolved, str) and resolved.strip():
                    return resolved.casefold()
        except (AttributeError, TypeError, ValueError):
            pass
        family_name = entry.get("family") or entry.get("familia")
        if isinstance(family_name, str) and family_name.strip():
            return family_name.casefold()
    return None


def extract_target(tool_name: str, tool_input: object) -> dict | None:
    """Extract a validated model target from the tool-specific payload.

    Before: receive a recognized tool name and an untrusted tool input object.
    During: read ``target`` for delegate_task or ``modelSelection`` for the two
    thread tools, rejecting malformed container or model types as unverified.
    After: return a target containing a non-empty string model, or ``None``.
    """
    if not isinstance(tool_input, dict):
        return None
    if tool_name == "mcp__t3-code__delegate_task":
        target = tool_input.get("target")
    elif tool_name in {
        "mcp__t3-code__t3_thread_launch",
        "mcp__t3-code__t3_thread_configure",
    }:
        model_selection = tool_input.get("modelSelection")
        if not isinstance(model_selection, dict):
            return None
        target = {
            "providerInstanceId": model_selection.get("instanceId")
            or model_selection.get("provider"),
            "model": model_selection.get("model"),
        }
    else:
        return None
    if not isinstance(target, dict):
        return None
    model = target.get("model")
    if not isinstance(model, str) or not model.strip():
        return None
    return target


def _header(tool_name: str, tool_input: object) -> tuple[str, str, str | None] | None:
    """Parse the provisional versioned cell header from an existing text field."""
    if not isinstance(tool_input, dict):
        return None
    fields = {
        "mcp__t3-code__delegate_task": ("task", "title"),
        "mcp__t3-code__t3_thread_launch": ("message", "title"),
    }.get(tool_name)
    if fields is None:
        return None
    for field in fields:
        value = tool_input.get(field)
        if not isinstance(value, str):
            continue
        match = CELL_HEADER_RE.search(value)
        if match:
            return (
                match.group("puesto"),
                match.group("familia"),
                match.group("celda"),
            )
    return None


def _consulta_fields(tool_name: str, tool_input: object):
    """Before: recibe la entrada de una herramienta.
    During: busca la cabecera de consulta en los mismos campos y orden que ``_header``.
    After: devuelve (autor, orden) si la primera cabecera valida es de consulta;
    ``None`` si la herramienta no tiene campos de texto, no hay ninguna linea de
    consulta o la primera cabecera valida es de otro puesto; ``False`` si hay una
    linea de consulta y ninguna cabecera valida.
    """
    fields = {
        "mcp__t3-code__delegate_task": ("task", "title"),
        "mcp__t3-code__t3_thread_launch": ("message", "title"),
    }.get(tool_name)
    if fields is None or not isinstance(tool_input, dict):
        return None
    texts = [tool_input.get(f) for f in fields if isinstance(tool_input.get(f), str)]
    if not any(CONSULTA_LINE_RE.search(text) for text in texts):
        return None
    for text in texts:
        match = CELL_HEADER_RE.search(text)
        if match:
            if match.group("puesto") != PUESTO_CONSULTA:
                return None
            return match.group("autor"), match.group("orden")
    return False


def _header_reviewer(tool_name: str, tool_input: object) -> str | None:
    """Return the optional reviewer model from a valid cell header."""
    if not isinstance(tool_input, dict):
        return None
    fields = {
        "mcp__t3-code__delegate_task": ("task", "title"),
        "mcp__t3-code__t3_thread_launch": ("message", "title"),
    }.get(tool_name)
    if fields is None:
        return None
    for field in fields:
        value = tool_input.get(field)
        if not isinstance(value, str):
            continue
        match = CELL_HEADER_RE.search(value)
        if match:
            return match.group("revisor")
    return None


def _is_usable_thread_id(thread_id: object) -> bool:
    """Return whether thread_id can name a thread: a non-blank string."""
    return isinstance(thread_id, str) and bool(thread_id.strip())


def _registry_entry(flight: Path, thread_id: object) -> tuple[dict | None, bool]:
    """Return the alta row and whether an existing registry is unreadable."""
    path = flight / "session_registry.json"
    if not path.exists():
        return None, False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        sessions = data.get("sessions") if isinstance(data, dict) else None
        if not isinstance(sessions, list) or not all(
            isinstance(item, dict) for item in sessions
        ):
            return None, True
    except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError):
        return None, True
    if not _is_usable_thread_id(thread_id):
        return None, False
    return next(
        (item for item in sessions if item.get("threadId") == thread_id), None
    ), False


def _is_registered_flight_worktree(flight: Path, cwd: Path) -> bool:
    """Return whether cwd is an IM/TR worktree registered by this flight."""
    if (_own_branch(cwd) or "").startswith("flight/"):
        return False
    path = flight / "session_registry.json"
    if not path.is_file():
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        sessions = data.get("sessions") if isinstance(data, dict) else None
        if not isinstance(sessions, list):
            return False
        resolved_cwd = cwd.resolve()
        conformance_module = "check_" + "cell_conformance.py"
        module_path = cwd / "scripts" / "flight" / conformance_module
        canonical_root = os.environ.get("AGENT_MOTOR_ROOT")
        if canonical_root and not module_path.is_file():
            module_path = (
                Path(canonical_root) / "scripts" / "flight" / conformance_module
            )
        spec = importlib.util.spec_from_file_location(
            "guard_cell_conformance_status", module_path
        )
        if not spec or not spec.loader:
            return False
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        is_activa = module.is_activa
        return any(
            isinstance(item, dict)
            and item.get("role") in {"implantacion", "triaje"}
            and is_activa(item.get("status"))
            and isinstance(item.get("worktree"), str)
            and Path(item["worktree"]).resolve() == resolved_cwd
            for item in sessions
        )
    except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError):
        return False


def _configure_cell(
    flight: Path, tool_input: dict, root: Path | None = None
) -> tuple[str, str | None, str | None] | None:
    """Derive ``(puesto, familia_autor)`` from a configured flight alta."""
    entry, corrupt = _registry_entry(flight, tool_input.get("threadId"))
    if corrupt:
        raise ValueError("registro de alta ilegible")
    if entry is None:
        # Declared gap: configuring a thread without a flight alta is not yet
        # controlled; this includes a missing registry in an ordinary session.
        return None
    role = entry.get("role")
    post = ALTA_ACCOUNT_POSTS.get(role)
    if not isinstance(post, str):
        return None
    effective_root = root or _root_from_cwd()
    registry_path = effective_root / "scripts" / "flight" / "registry_ops.py"
    canonical_root = os.environ.get("AGENT_MOTOR_ROOT")
    if (
        canonical_root
        and not (effective_root / "scripts" / "pre_handoff_guard.py").is_file()
    ):
        registry_path = Path(canonical_root) / "scripts" / "flight" / "registry_ops.py"
    spec = importlib.util.spec_from_file_location(
        "guard_registry_ops_author", registry_path
    )
    if not spec or not spec.loader:
        raise ImportError("registry_ops ausente")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    family_name, _reason = module._familia_autor(entry, role)
    normalized_family = family_name.strip() if isinstance(family_name, str) else None
    cell = {"implantacion": "im", "triaje": "tr"}.get(role)
    return post, normalized_family, cell


def _registered_cell_for_worktree(  # noqa: C901
    flight: Path, cwd: Path, root: Path | None = None
) -> tuple[str | None, str, str | None, str | None, str | None] | None:
    """Derive P34 identity from the active registry row owning ``cwd``."""
    path = flight / "session_registry.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        sessions = data.get("sessions") if isinstance(data, dict) else None
        if not isinstance(sessions, list):
            return None
        effective_root = root or _root_from_cwd()
        registry_path = effective_root / "scripts" / "flight" / "registry_ops.py"
        spec = importlib.util.spec_from_file_location(
            "guard_registry_ops_worktree_cell", registry_path
        )
        if not spec or not spec.loader:
            return None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        for item in sessions:
            role = item.get("role") if isinstance(item, dict) else None
            if role not in {"implantacion", "triaje"}:
                continue
            if not isinstance(item.get("worktree"), str):
                continue
            if Path(item["worktree"]).resolve() != cwd.resolve():
                continue
            is_active = getattr(module, "_claim_is_active", None)
            if callable(is_active) and not is_active(item):
                continue
            family_name, _reason = module._familia_autor(item, role)
            family_name = family_name.strip() if isinstance(family_name, str) else None
            cell = {"implantacion": "im", "triaje": "tr"}[role]
            posts = (
                item.get("celda_asignacion", {})
                .get("resolucion", {})
                .get("puestos", {})
            )
            author_post = "im.builder" if role == "implantacion" else "tr.escritor"
            if role == "triaje" and author_post not in posts:
                author_post = "tr.triador"
            reviewer_post = {"implantacion": "im.revisor", "triaje": "tr.revisor"}[role]
            author_data = posts.get(author_post)
            reviewer_data = posts.get(reviewer_post)
            author_data = author_data if isinstance(author_data, dict) else {}
            reviewer_data = reviewer_data if isinstance(reviewer_data, dict) else {}

            def clean_model(data):
                """Normalize an optional frozen post model."""
                value = data.get("model")
                return (
                    value.strip() if isinstance(value, str) and value.strip() else None
                )

            reviewer_family = reviewer_data.get("familia")
            reviewer_family = (
                reviewer_family.strip()
                if isinstance(reviewer_family, str) and reviewer_family.strip()
                else None
            )
            author_model = clean_model(author_data) if family_name else None
            return (
                family_name,
                cell,
                author_model,
                reviewer_family,
                clean_model(reviewer_data) if reviewer_family else None,
            )
    except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError):
        return None
    return None


def _assignment_candidate(
    root: Path, assignments: dict, backend_keys: dict, puesto: str
):
    """Resolve the first eligible candidate through resolver_asignacion."""
    resolver_path = root / "scripts" / "flight" / "resolver_asignacion.py"
    if resolver_path.is_file():
        spec = importlib.util.spec_from_file_location(
            "guard_resolver_asignacion", resolver_path
        )
        if spec and spec.loader:
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module.resolve(assignments, puesto, backend_keys)
    data = assignments.get(puesto)
    for candidate in data.get("candidatos", []) if isinstance(data, dict) else []:
        key = candidate.get("backend_key") or candidate.get("registro_backend_key")
        info = backend_keys.get(key, {}) if key else candidate
        if key and info.get("status") != "active":
            continue
        return {
            "candidato": candidate,
            "info": {
                "model": info.get("model", candidate.get("model")),
                "familia": info.get("family", candidate.get("familia")),
            },
        }
    return None


def _ladder_models(
    root: Path, assignments: dict, backend_keys: dict, puesto: str
) -> list[str]:
    """Return the active model names declared in a post's candidate ladder.

    Before: ``assignments`` and ``backend_keys`` contain the declared roster.
    During: normalize the canonical post and each candidate through the
        resolver's ``candidate_info`` helper, without resolving a winner.
    After: return the distinct non-empty model names in declaration order.
    """
    resolver_path = root / "scripts" / "flight" / "resolver_asignacion.py"
    canonical_root = os.environ.get("AGENT_MOTOR_ROOT")
    if canonical_root and not resolver_path.is_file():
        resolver_path = (
            Path(canonical_root) / "scripts" / "flight" / "resolver_asignacion.py"
        )
    if not resolver_path.is_file():
        return []
    spec = importlib.util.spec_from_file_location(
        "guard_resolver_asignacion_ladder", resolver_path
    )
    if not spec or not spec.loader:
        return []
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    canonical_post = module._canonical_post(puesto)
    data = assignments.get(canonical_post)
    if not isinstance(data, dict) or not isinstance(data.get("candidatos"), list):
        return []
    models = []
    for candidate in data["candidatos"]:
        try:
            info = module.candidate_info(candidate, backend_keys)
        except (AttributeError, KeyError, TypeError, ValueError):
            key = candidate.get("backend_key") if isinstance(candidate, dict) else None
            info = backend_keys.get(key, {}) if key else candidate
        model = info.get("model") if isinstance(info, dict) else None
        if isinstance(model, str) and model.strip() and model not in models:
            models.append(model)
    return models


def _reject_cell_outside_ladder(
    puesto: str, failed_model: str, admitted_models: list[str]
) -> int:
    """Reject a model that cannot be probed as a candidate of the cell.

    Before: the requested model is absent from the post's declared ladder.
    During: emit the explicit out-of-ladder diagnosis and the sanctioned-path
        limitation without suggesting an unusable receipt command.
    After: return the cell rejection status ``2``.
    """
    admitted = ", ".join(admitted_models) if admitted_models else "ninguno"
    message = (
        f"nivel-no-autorizado: el modelo {failed_model} no pertenece a la "
        f"escalera de {puesto}. Modelos admitidos: {admitted}. "
        "No existe una via de excepcion sancionada para modelos fuera de la "
        "escalera; la desviacion exige decision y cambio de configuracion."
        + CONSULTA_HINT
    )
    print(json.dumps({"additionalContext": message}))
    print(message, file=sys.stderr)
    return 2


def _eligible_lens_specs(
    root: Path,
    assignments: dict,
    backend_keys: dict,
    author_family: str,
    celda: str,
    author_model: str | None = None,
    reviewer_family: str | None = None,
    reviewer_model: str | None = None,
    otros_revisores: tuple[tuple[str, str | None], ...] = (),
):
    """Resolve exactly the two P34 lenses for one author and one cell.

    Before: ``assignments`` and ``backend_keys`` are the loaded declaration,
        and author/cell metadata is verified.
    During: resolve the cell reviewer family and delegate the whole choice to
        ``resolve_panel_lentes_p34``.
    After: return the two panel resolution objects in revision order.
    """
    module_path = root / "scripts" / "flight" / "resolver_asignacion.py"
    canonical_root = os.environ.get("AGENT_MOTOR_ROOT")
    if canonical_root and not module_path.is_file():
        module_path = (
            Path(canonical_root) / "scripts" / "flight" / "resolver_asignacion.py"
        )
    spec = importlib.util.spec_from_file_location(
        "guard_resolver_panel_lenses", module_path
    )
    if not spec or not spec.loader:
        raise ImportError("resolver_asignacion ausente")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    cells = (celda,) if celda in {"im", "tr"} else ("im", "tr")
    if len(cells) == 2:
        writers = {"im": "im.builder", "tr": "tr.escritor"}
        matching = tuple(
            cell
            for cell in cells
            if author_family.casefold()
            in {
                module.candidate_info(candidate, backend_keys)["familia"].casefold()
                for candidate in assignments[writers[cell]]["candidatos"]
            }
        )
        cells = matching or cells
    panels = []
    for cell in cells:
        reviewer_post = {"im": "im.revisor", "tr": "tr.revisor"}[cell]
        if cell == celda and reviewer_family:
            effective_reviewer_family = reviewer_family
            effective_reviewer_model = reviewer_model
        else:
            reviewer = module.resolve(
                assignments,
                reviewer_post,
                backend_keys,
                excluir_familias=(author_family,),
            )
            effective_reviewer_family = reviewer["info"]["familia"]
            effective_reviewer_model = None
        effective_others = tuple((family, model) for family, model in otros_revisores)
        panel = module.resolve_panel_lentes_p34(
            assignments,
            backend_keys,
            author_family,
            effective_reviewer_family,
            celda=cell,
            autor_modelo=author_model if cell == celda else None,
            revisor_modelo=effective_reviewer_model,
            otros_revisores=effective_others,
        )
        panels.append([panel[role] for role in ("revision_1", "revision_2")])
    if len(panels) == 1:
        return panels[0]
    tr_models = {item["info"]["model"] for item in panels[1]}
    return [item for item in panels[0] if item["info"]["model"] in tr_models]


def _load_flight_module(root: Path, name: str):
    """Before: recibe la raiz del motor y el nombre de un modulo de vuelo.
    During: carga el modulo desde la raiz dada o desde ``AGENT_MOTOR_ROOT``.
    After: devuelve el modulo cargado o lanza ``ImportError`` si falta.
    """
    path = root / "scripts" / "flight" / f"{name}.py"
    canonical_root = os.environ.get("AGENT_MOTOR_ROOT")
    if canonical_root and not path.is_file():
        path = Path(canonical_root) / "scripts" / "flight" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"guard_consulta_{name}", path)
    if not path.is_file() or not spec or not spec.loader:
        raise ImportError(f"{name} ausente")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _consulta_gate(
    root: Path,
    author_family: str,
    fields: tuple[str | None, str | None],
    model: str,
    backend_keys: dict,
    assignments: dict,
) -> int | None:
    """Before: recibe una cabecera de consulta bien formada.
    During: comprueba familia, orden, candidato elegible, autor, relación y mensaje.
    After: devuelve ``None`` si pasa o 2 tras rechazar sin abrir un recibo.
    """

    def reject(reason: str) -> int:
        """Before: recibe un motivo de rechazo.
        During: añade la cabecera correcta al motivo.
        After: rechaza con código 2 sin crear un recibo.
        """
        return _reject_cell_without_receipt(
            f"{reason}; cabecera: {CONSULTA_HEADER}", PUESTO_CONSULTA, model
        )

    author_model, order_id = fields
    known = _known_families(root, backend_keys)
    if author_family.casefold() not in known:
        return reject("familia de autor no verificable")
    if not order_id:
        return reject("falta orden=, el messageId del mensaje del usuario que lo pide")
    resolver = _load_flight_module(root, "resolver_asignacion")
    eligible = resolver.candidatos_elegibles(assignments, PUESTO_CONSULTA, backend_keys)
    info = next((item for item in eligible if item["model"] == model), None)
    if info is None:
        names = ", ".join(dict.fromkeys(i["model"] for i in eligible)) or "ninguno"
        return reject(f"modelo no declarado; admitidos: {names}")
    if author_model:
        declared = _semantic_family(root, backend_keys, author_model, None)
        if declared is None or declared != author_family.casefold():
            return reject(f"autor={author_model} no es un modelo de {author_family}")
    relation = (
        resolver.relacion_modelos(
            (author_family, author_model), (info["familia"], model)
        )
        if author_model
        else "distinto"
        if info["familia"].casefold() != author_family.casefold()
        else "familia"
    )
    if relation != "distinto":
        return reject(
            "es de la familia del autor: declara autor=<modelo que lo escribio>"
            if relation == "familia"
            else f"es el mismo modelo que el autor {author_model} o no se puede distinguir"
        )
    decision = _load_flight_module(root, "user_msgs").validate_user_message_id(order_id)
    if not decision.valid:
        return reject(
            f"orden={order_id} no es un mensaje del usuario ({decision.code})"
        )
    return None


def _known_families(root: Path, backend_keys: dict) -> set[str]:
    """Return the whitelist from MODEL_FAMILY_MAP plus registered backends."""
    known = {
        value.casefold()
        for entry in backend_keys.values()
        if isinstance(entry, dict)
        for value in (entry.get("family"), entry.get("familia"))
        if isinstance(value, str) and value.strip()
    }
    module_path = root / "scripts" / "ensemble_dispatch.py"
    canonical_root = os.environ.get("AGENT_MOTOR_ROOT")
    if canonical_root and not module_path.is_file():
        module_path = Path(canonical_root) / "scripts" / "ensemble_dispatch.py"
    if module_path.is_file():
        spec = importlib.util.spec_from_file_location(
            "guard_ensemble_families", module_path
        )
        if spec and spec.loader:
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            family_map = getattr(module, "MODEL_FAMILY_MAP", {})
            known.update(
                value.casefold()
                for value in family_map.values()
                if isinstance(value, str) and value.strip()
            )
    return known


def _cell_gate(  # noqa: C901
    root: Path,
    flight: Path,
    header: tuple[str, str, str | None] | None,
    cell_identity: tuple[str, str, str | None],
    target: dict,
    model: str,
    backend_keys: dict,
    assignments: dict,
    author_model: str | None = None,
    reviewer_family: str | None = None,
    reviewer_model: str | None = None,
    header_reviewer: str | None = None,
) -> int | None:
    """Apply cell placement and family policy, returning a rejection if needed."""
    puesto, author_family, celda = cell_identity
    if puesto in RETIRED_POSTS:
        return _reject(RETIRED_POSTS[puesto])
    known_families = _known_families(root, backend_keys)
    if puesto in REVIEWER_POSTS_REQUIRING_AUTHOR and (
        not author_family or author_family.casefold() not in known_families
    ):
        return _reject_cell(
            f"familia de autor no verificable para {puesto}",
            puesto,
            model,
            root,
            flight,
        )
    author_family_key = author_family.casefold() if author_family else None
    provider_instance = target.get("providerInstanceId")
    actual_family = _semantic_family(root, backend_keys, model, provider_instance)
    if puesto == "lentes_p34":
        if celda not in {"im", "tr"} and _receipt_valid(flight, puesto, model):
            return None
        try:
            panel = _eligible_lens_specs(
                root,
                assignments,
                backend_keys,
                author_family,
                celda,
                author_model=author_model,
                reviewer_family=reviewer_family,
                reviewer_model=reviewer_model,
                otros_revisores=tuple(
                    (
                        (
                            _semantic_family(root, backend_keys, header_reviewer, None),
                            header_reviewer,
                        ),
                    )
                    if header_reviewer
                    else ()
                ),
            )
        except Exception as exc:
            if "papeles" in str(exc):
                return _reject_cell_without_receipt(
                    f"{exc}; actualiza la rama para cargar la declaracion vigente",
                    puesto,
                    model,
                )
            raise
        free_models = {spec["info"]["model"] for spec in panel}
        reviewer_family_key = reviewer_family.casefold() if reviewer_family else None
        if (
            reviewer_family_key
            and reviewer_model
            and header_reviewer is None
            and actual_family == reviewer_family_key
            and model in free_models
            and not _receipt_valid(flight, puesto, model)
        ):
            header_text = (
                f"CELDA puesto={puesto} familia_autor={author_family}"
                f" celda={celda} revisor={reviewer_model}"
            )
            return _reject_cell_without_receipt(
                f"la lente {model} es de la familia del revisor: escribe la cabecera "
                f"{header_text}, donde {reviewer_model} es el modelo con el que "
                f"corre de verdad la sesion que revisa (la celda pidio {reviewer_model})",
                puesto,
                model,
            )
        needs_receipt = (
            actual_family is None
            or model not in free_models
            or (
                author_model is None
                and author_family_key
                and actual_family == author_family_key
            )
        )
        if needs_receipt and not _receipt_valid(flight, puesto, model):
            reason = (
                f"familia no resoluble para {model}"
                if actual_family is None
                else f"modelo no elegible para {puesto}"
            )
            return _reject_cell(reason, puesto, model, root, flight)
        return None
    ladder_models = _ladder_models(root, assignments, backend_keys, puesto)
    if model not in ladder_models and not _receipt_valid(flight, puesto, model):
        return _reject_cell_outside_ladder(puesto, model, ladder_models)
    resolved = _assignment_candidate(root, assignments, backend_keys, puesto)
    if resolved is None:
        return _reject_cell(
            f"puesto sin candidato elegible: {puesto}", puesto, model, root, flight
        )
    expected_model = resolved["info"].get("model")
    expected_family = resolved["info"].get("familia")
    if (
        actual_family is None
        or model != expected_model
        or (
            puesto in REVIEWER_POSTS_REQUIRING_AUTHOR
            and author_family_key
            and actual_family == author_family_key
        )
        or (expected_family and actual_family != str(expected_family).casefold())
    ) and not _receipt_valid(flight, puesto, model):
        reason = (
            f"familia no resoluble para {model}"
            if actual_family is None
            else f"modelo no elegible para {puesto}"
        )
        return _reject_cell(reason, puesto, model, root, flight)
    return None


def _receipt_valid(flight: Path, puesto: str, model: str) -> bool:
    """Accept only a recent, successful, closed-motive probe receipt."""
    paths = (
        flight / "reserve-receipts.jsonl",
        flight / "reserve_receipts.jsonl",
        flight / "registry_changes.jsonl",
    )
    try:
        lines = []
        for path in paths:
            if path.is_file():
                lines.extend(path.read_text(encoding="utf-8").splitlines())
    except (OSError, UnicodeError):
        return False
    now = _datetime.datetime.now(_datetime.timezone.utc)
    for line in reversed(lines):
        try:
            item = json.loads(line)
            stamp = _datetime.datetime.fromisoformat(
                str(item.get("hora", "")).replace("Z", "+00:00")
            )
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=_datetime.timezone.utc)
            age = (now - stamp.astimezone(_datetime.timezone.utc)).total_seconds()
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        receipt_post = item.get("puesto") or item.get("cadena")
        failed = item.get("fallido") or item.get("fallidos")
        if isinstance(failed, str):
            failed = [failed]
        if (
            receipt_post == puesto
            and item.get("motivo") in VALID_RECEIPT_REASONS
            and item.get("rc") == 0
            and 0 <= age <= RECEIPT_EXPIRY_SECONDS
            and (
                model in failed
                or model == item.get("modelo_fallido")
                or model in (item.get("modelo_fallido") or [])
            )
        ):
            return True
    return False


def matching_entries(backend_keys: dict, model: str) -> list[dict]:
    """Find every active registry entry whose model exactly matches.

    Before: receive the validated backend-key mapping and model string.
    During: ignore provider instance and retain active entries by model only.
    After: return all matching entry dictionaries for policy aggregation.
    """
    return [
        entry
        for entry in backend_keys.values()
        if isinstance(entry, dict)
        and entry.get("status") == "active"
        and entry.get("model") == model
    ]


def worst_level(entries: list[dict]) -> str | None:
    """Return the most restrictive known level among matching entries.

    Before: receive the active entries for one model.
    During: flatten ``niveles`` or the legacy ``nivel`` and rank known values.
    After: return the highest known level, or ``None`` when none is known.
    """
    levels = []
    for entry in entries:
        values = entry.get("niveles") or [entry.get("nivel")]
        if isinstance(values, str):
            values = [values]
        if isinstance(values, list):
            levels.extend(level for level in values if level in LEVEL_ORDER)
    return max(levels, key=LEVEL_ORDER.get) if levels else None


def table_authorizes(
    asignaciones: dict, entry_codes: set[str], puesto_pedido: str | None = None
) -> bool:
    """Check for a candidate linked to a matching entry by its own UUID36.

    Before: receive assignments, the active registry codes for one model, and the requested post or ``None``.
    During: inspect all posts and require an ordered UUID36, skipping ``bucle_consulta`` unless that post was requested.
    After: return true only for a valid table authorization.
    """
    for nombre, puesto in asignaciones.items():
        if nombre == PUESTO_CONSULTA and puesto_pedido != PUESTO_CONSULTA:
            continue
        if not isinstance(puesto, dict):
            continue
        candidates = puesto.get("candidatos", [])
        if not isinstance(candidates, list):
            continue
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            code = candidate.get("backend_key") or candidate.get("registro_backend_key")
            if code not in entry_codes:
                continue
            order = candidate.get("orden") or {}
            if not isinstance(order, dict):
                continue
            message_id = order.get("messageId")
            if isinstance(message_id, str) and UUID36_RE.fullmatch(message_id):
                return True
    return False


def _load_registry(root: Path) -> tuple[dict, dict] | None:
    """Load the minimal registry surfaces required by this guard.

    Before: receive the resolved project root.
    During: load agents.json and validate a non-empty backend-key mapping.
    After: return backend keys and assignments, or ``None`` on invalid input.
    """
    try:
        config = json.loads(
            (root / ".agent" / "config" / "agents.json").read_text(encoding="utf-8")
        )
        registry = config.get("ensemble_registry")
        backend_keys = (
            registry.get("backend_keys") if isinstance(registry, dict) else None
        )
        asignaciones = config.get("asignaciones", {})
        if not isinstance(backend_keys, dict) or not backend_keys:
            return None
        if not isinstance(asignaciones, dict):
            return None
        return backend_keys, asignaciones
    except (
        OSError,
        UnicodeError,
        json.JSONDecodeError,
        AttributeError,
        TypeError,
        ValueError,
    ):
        return None


def _load_scope_authorization(root: Path):
    """Load the first usable out-of-flight authorization query function.

    Before: receive the project root and the optional motor-root environment.
    During: choose the first existing authorization module, load its sibling
        imports in an isolated module registration, and resolve the query.
    After: return ``consultar_autorizacion_por_ambito`` or ``None`` on any
        missing, invalid, or unloadable source.
    """
    try:
        candidates = [root / "scripts" / "flight" / "autorizacion_fuera_vuelo.py"]
        motor_env = os.environ.get("AGENT_MOTOR_ROOT", "").strip()
        if motor_env:
            candidates.append(
                Path(motor_env) / "scripts" / "flight" / "autorizacion_fuera_vuelo.py"
            )
        link_path = root / ".agent" / "config" / "motor_destination_link.json"
        if link_path.is_file():
            link = json.loads(link_path.read_text(encoding="utf-8-sig"))
            motor_root = link.get("motor_root") if isinstance(link, dict) else None
            if isinstance(motor_root, str) and motor_root.strip():
                candidates.append(
                    Path(motor_root)
                    / "scripts"
                    / "flight"
                    / "autorizacion_fuera_vuelo.py"
                )
        module_path = next((path for path in candidates if path.is_file()), None)
        if module_path is None:
            return None
        spec = importlib.util.spec_from_file_location(
            "guard_autorizacion_fuera_vuelo", module_path
        )
        if spec is None or spec.loader is None:
            return None
        module = importlib.util.module_from_spec(spec)
        module_name = spec.name
        module_dir = str(module_path.parent)
        sys.path.insert(0, module_dir)
        sys.modules[module_name] = module
        try:
            spec.loader.exec_module(module)
        finally:
            if sys.path and sys.path[0] == module_dir:
                sys.path.pop(0)
            sys.modules.pop(module_name, None)
        query = getattr(module, "consultar_autorizacion_por_ambito", None)
        return query if callable(query) else None
    except Exception:
        return None


def _out_of_flight_denial(  # noqa: C901
    root: Path, provider_instance: object, model: str, entries: list[dict]
) -> str | None:
    """Consult the user authorization ledger for a strict high-level model.

    Before: receive the destination, provider instance, model, and active
        registry entries after the flight path has been ruled out.
    During: try the matching provider first when unambiguous, recording one
        successful use at most and retaining the last denial reason otherwise.
    After: return ``None`` when authorized or the canonical denial reason.
    """
    query = _load_scope_authorization(root)
    if query is None:
        return "autorizacion-fuera-vuelo-no-cargable"
    backends = []
    for entry in entries:
        backend = entry.get("backend") if isinstance(entry, dict) else None
        if isinstance(backend, str) and backend and backend not in backends:
            backends.append(backend)
    if isinstance(provider_instance, str) and provider_instance:
        provider_backend = provider_instance.split("_", 1)[0]
        if provider_backend in backends:
            backends = [provider_backend]
    if not backends:
        return "nivel no autorizado"
    last_reason = "authorization-missing"
    for backend in backends:
        try:
            decision = query(
                destino=root,
                backend=backend,
                modelo=model,
                superficie="guard_model_level",
                ahora=_datetime.datetime.now(_datetime.timezone.utc),
                store_path=None,
                registrar_uso=True,
            )
        except Exception:
            return "autorizacion-fuera-vuelo-no-cargable"
        if getattr(decision, "allowed", False):
            return None
        reason = getattr(decision, "reason", None)
        if isinstance(reason, str) and reason:
            last_reason = reason
    return f"nivel no autorizado (fuera de vuelo: {last_reason})"


def siglas_de_destinos(lista: Path) -> dict[str, str]:
    """Read the destinations that have their own flight team.

    Before: ``lista`` is ``destinos_con_equipo.json`` of the motor's flight workspace.
    During: map each ``proyecto`` (folder name, lower case) to its ``siglas``.
    After: return the map, empty without a file; raise ``ValueError`` if it cannot be trusted.
    """
    if not lista.is_file():
        return {}
    try:
        rows = json.loads(lista.read_text(encoding="utf-8"))["destinos"]
        found = {str(row["proyecto"]).lower(): row["siglas"] for row in rows}
        good = len(found) == len(set(found.values())) == len(rows) and all(
            re.fullmatch(r"[A-Z]{2,5}", siglas) for siglas in found.values()
        )
    except (AttributeError, KeyError, OSError, RecursionError, TypeError) as exc:
        raise ValueError(f"{lista.name} ilegible") from exc
    if not good:
        raise ValueError(f"{lista.name} con filas repetidas o siglas invalidas")
    return found


def destino_con_equipo(root: Path) -> tuple[Path, str] | None:
    """Tell whether ``root`` belongs to a destination with its own flight team.

    Before: ``root`` is a repository root; only a destination (or a worktree of it) has a link.
    During: follow the link to the list, and look for the folder of ``destination_root`` in it.
    After: return the motor root that holds the panel and the initials, or ``None``; an
        untrustworthy list raises ``ValueError``.
    """
    link = root / ".agent" / "config" / "motor_destination_link.json"
    try:
        data = json.loads(link.read_text(encoding="utf-8-sig"))
        workspace, name = data["motor_workspace_root"], Path(data["destination_root"])
        motor = Path(data["motor_root"])
        lista = Path(workspace) / DESTINOS_EQUIPO_RELPATH
    except (KeyError, OSError, RecursionError, TypeError, ValueError):
        return None
    siglas = siglas_de_destinos(lista).get(name.name.lower())
    return None if siglas is None else (motor, siglas)


def modelos_en_destinos(motor: Path, backend_keys: dict) -> dict[str, str]:
    """Read which models of the panel are replaced in every destination, and by which.

    Before: ``motor`` holds the panel and ``backend_keys`` its registered models.
    During: read the ``modelos_en_destinos`` table; keys that start with ``_`` are notes.
    After: return the map, maybe empty; raise ``ValueError`` if the table is missing, names a
        model the registry does not know, or a replacement is not active or is itself replaced.
    """
    path = motor / ".agent" / "config" / "agents.json"
    table = json.loads(path.read_text(encoding="utf-8")).get(TABLA_DESTINOS)
    if not isinstance(table, dict):
        raise ValueError(
            f"agents.json del motor sin la tabla {TABLA_DESTINOS}: avisa al motor"
        )
    entries = [entry for entry in backend_keys.values() if isinstance(entry, dict)]
    known = {entry.get("model") for entry in entries}
    active = {
        entry.get("model") for entry in entries if entry.get("status") == "active"
    }
    swaps = {old: new for old, new in table.items() if not old.startswith("_")}
    for old, new in swaps.items():
        problem = None
        if old not in known:
            problem = f"{old} no esta en el registro"
        elif not isinstance(new, str) or new not in active:
            problem = f"el sustituto de {old} no es un modelo activo"
        elif new in swaps:
            problem = f"el sustituto de {old} esta retirado a su vez"
        if problem:
            raise ValueError(f"{TABLA_DESTINOS}: {problem}; avisa al motor")
    return swaps


def _co_destino_problem(
    tool_name: str, tool_input: dict, siglas: set[str], assignments: dict
) -> str | None:
    """Tell why a launch cannot use the post of a destination's coordinator.

    Before: the header says ``co_destino``; ``siglas`` are the ones of the known destinations.
    During: require a first-level thread, a ``CO-<siglas>-n`` title and the effort of the panel.
    After: return the reason, or ``None``. The model is checked against the ladder elsewhere.
    """
    title = str(tool_input.get("title"))
    match = re.match(r"CO-([A-Z]{2,5})-[0-9]{1,4}(?:\s|$)", title)
    if tool_name != "mcp__t3-code__t3_thread_launch" or not match:
        return "co_destino es solo para abrir un hilo titulado CO-<siglas>-n"
    if match[1] not in siglas:
        return f"las siglas {match[1]} no estan en la lista de destinos con equipo"
    candidates = (assignments.get(PUESTO_CO_DESTINO) or {}).get("candidatos") or []
    selection = tool_input.get("modelSelection") or {}
    options = selection.get("options") or []
    pairs = (
        options.items()
        if isinstance(options, dict)
        else [(item.get("id"), item.get("value")) for item in options]
    )
    effort = dict(pairs).get("effort")
    wanted = {
        item.get("effort")
        for item in candidates
        if item.get("model") == selection.get("model")
    }
    if wanted and effort not in wanted:
        return f"co_destino va con effort={'/'.join(sorted(map(str, wanted)))}, no {effort}"
    return None


def _destino_gate(  # noqa: C901
    tool_name: str, tool_input: object, motor: Path, siglas: str
) -> int:
    """Check a dispatch made by a destination's own team against the motor's panel.

    Before: there is no flight here and the destination is in the list.
    During: require model, cell header and a model of that post's ladder, once the models the
        user has withdrawn from the destinations are replaced; a reviewer post needs an author
        of another family. Any rung is good: a destination has no reserve receipts.
    After: return 0 for an accepted dispatch and 2 for a rejection.
    """
    target = extract_target(tool_name, tool_input)
    configure = tool_name == "mcp__t3-code__t3_thread_configure"
    if target is None:
        given = tool_input if isinstance(tool_input, dict) else {"modelSelection": 0}
        if configure and given.get("modelSelection") is None:
            return 0
        return _reject_cell_metadata("modelo explicito ausente", tool_name)
    loaded = _load_registry(motor)
    if loaded is None:
        return _inactive("agents.json del motor no carga")
    backend_keys, assignments = loaded
    model = target["model"]
    swaps = modelos_en_destinos(motor, backend_keys)

    premium = {
        entry.get("model")
        for entry in backend_keys.values()
        if isinstance(entry, dict) and entry.get("nivel") == "premium"
    }

    def named(names: list[str]) -> list[str]:
        """Mark the models that need the user's order, the only ones that do."""
        return [f"{name}{PREMIUM_NOTE}" if name in premium else name for name in names]

    def ladder_of(post: str) -> list[str]:
        rungs = _ladder_models(motor, assignments, backend_keys, post)
        if post == PUESTO_CO_DESTINO:
            return rungs
        return list(dict.fromkeys(swaps.get(name, name) for name in rungs))

    if configure:
        admitted = {
            name
            for post in assignments
            if post not in COORDINADORAS
            for name in ladder_of(post)
        }
        if model in admitted:
            return 0
        if swaps.get(model) in admitted:
            return _reject_cell_without_receipt(
                f"en un destino no se usa {model}: usa {swaps[model]}",
                "un hilo abierto",
                model,
            )
        return _reject_cell_outside_ladder(
            "un IM, un TR o un ayudante", model, named(sorted(admitted))
        )
    header = _header(tool_name, tool_input)
    if header is None:
        return _reject_cell_metadata("cabecera CELDA ausente o mal formada", tool_name)
    puesto, author_family, _celda = header
    if puesto == PUESTO_CONSULTA:
        consulta = _consulta_fields(tool_name, tool_input)
        if not isinstance(consulta, tuple):
            return _reject_cell_without_receipt(
                f"cabecera de consulta mal formada; usa: {CONSULTA_HEADER}",
                puesto,
                model,
            )
        result = _consulta_gate(
            motor, author_family, consulta, model, backend_keys, assignments
        )
        return 0 if result is None else result
    if puesto in COORDINADORAS - {PUESTO_CO_DESTINO}:
        return _reject_cell_without_receipt(
            f"en un destino la coordinadora va con puesto={PUESTO_CO_DESTINO}",
            puesto,
            model,
        )
    ladder = ladder_of(puesto)
    if model not in ladder and swaps.get(model) in ladder:
        return _reject_cell_without_receipt(
            f"en un destino no se usa {model}: lanza {swaps[model]}", puesto, model
        )
    if model not in ladder:
        return _reject_cell_outside_ladder(puesto, model, named(ladder))
    problem = None
    if puesto == PUESTO_CO_DESTINO:
        problem = _co_destino_problem(tool_name, tool_input, {siglas}, assignments)
    elif puesto in REVIEWER_POSTS_REQUIRING_AUTHOR:
        author = author_family.casefold()
        instance = target.get("providerInstanceId")
        if author not in _known_families(motor, backend_keys):
            problem = f"familia de autor no verificable para {puesto}"
        elif _semantic_family(motor, backend_keys, model, instance) in {None, author}:
            problem = f"{model} es de la familia del autor, o no se sabe"
    if problem:
        return _reject_cell_without_receipt(problem, puesto, model)
    note = PREMIUM_NOTE if model in premium else ""
    print(json.dumps({"additionalContext": f"modelo del panel{note}"}))
    return 0


def _main_impl() -> int:  # noqa: C901
    """Run the fail-closed model dispatch policy.

    Before: receive the Claude PreToolUse JSON payload on standard input.
    During: validate the matching tool, target, registry, model level, table
    authorization, out-of-flight strict-family authorization, and same-provider
    paid-access rule.
    After: return 0 for accepted or unverified inputs and 2 for rejection.
    """
    root = _root_from_cwd()
    try:
        payload = json.load(sys.stdin)
    except (json.JSONDecodeError, OSError, UnicodeError):
        return _inactive("entrada JSON ilegible")
    if not isinstance(payload, dict):
        return _inactive("entrada JSON no es un objeto")
    tool_name = payload.get("tool_name")
    if tool_name not in EXPECTED_MATCHERS:
        return _inactive("matcher no reconocido")
    if not _settings_active(root, tool_name):
        return _inactive("settings.json ausente, invalido o matcher mutado")
    registry_root = _effective_motor_root(root)
    flight = _flight_from_root(registry_root)
    tool_input = payload.get("tool_input")
    # A flight found through the link is the motor's: it does not cover a destination
    # with a team. Only the repository that holds the flight is skipped.
    own_flight = flight is not None and root in flight.parents
    equipo = None if own_flight else destino_con_equipo(root)
    if equipo is not None:
        return _destino_gate(tool_name, tool_input, *equipo)
    header = _header(tool_name, tool_input)
    header_reviewer = _header_reviewer(tool_name, tool_input)
    consulta = _consulta_fields(tool_name, tool_input)
    if consulta is False and flight is not None:
        return _reject_cell_without_receipt(
            f"cabecera de consulta mal formada; usa: {CONSULTA_HEADER}",
            PUESTO_CONSULTA,
            "sin comprobar",
        )
    is_cell = False
    if flight is not None and tool_name == "mcp__t3-code__t3_thread_launch":
        is_cell = True
    elif flight is not None and tool_name == "mcp__t3-code__delegate_task":
        is_cell = _is_registered_flight_worktree(flight, registry_root)
    target = extract_target(tool_name, payload.get("tool_input"))
    if target is None:
        if is_cell:
            return _reject_cell_metadata(
                "modelo explicito ausente en lanzamiento de celda", tool_name
            )
        if header is not None:
            return _reject_cell_metadata(
                "modelo explicito ausente en cabecera CELDA", tool_name
            )
        if flight is not None and tool_name == "mcp__t3-code__t3_thread_configure":
            try:
                configure_identity = _configure_cell(
                    flight, payload.get("tool_input", {}), registry_root
                )
                if configure_identity is not None and configure_identity[1]:
                    return _reject_cell_metadata(
                        "modelo explicito ausente en lanzamiento de celda", tool_name
                    )
            except ValueError:
                return _inactive("registro de alta ilegible")
        if flight is None and tool_name in {
            "mcp__t3-code__delegate_task",
            "mcp__t3-code__t3_thread_launch",
        }:
            return _reject_cell_metadata(
                "modelo explicito ausente en lanzamiento de dispatch", tool_name
            )
        if (
            flight is None
            and tool_name == "mcp__t3-code__t3_thread_configure"
            and (
                not isinstance(tool_input, dict)
                or tool_input.get("modelSelection") is not None
            )
        ):
            return _reject_cell_metadata(
                "modelo explicito ausente en modelSelection", tool_name
            )
        print(
            json.dumps(
                {
                    "additionalContext": "NO VERIFICADO: destino no explicito; se permite."
                }
            )
        )
        return 0
    cell_identity = None
    cell_author_model = None
    cell_reviewer_family = None
    cell_reviewer_model = None
    if flight is not None and tool_name == "mcp__t3-code__t3_thread_configure":
        try:
            cell_identity = _configure_cell(
                flight, payload.get("tool_input", {}), registry_root
            )
        except ValueError:
            return _inactive("registro de alta ilegible")
        if not _is_usable_thread_id(payload.get("tool_input", {}).get("threadId")):
            return _reject_cell_without_receipt(
                "threadId ausente o no utilizable en t3_thread_configure; repite la "
                "llamada con el de tu hilo (campo parentThreadId de "
                "orchestrator_capabilities)",
                "configurar el modelo",
                target["model"],
            )
    elif is_cell:
        if header is None:
            return _reject_cell_metadata(
                "cabecera CELDA ausente o mal formada", tool_name
            )
        if tool_name == "mcp__t3-code__t3_thread_launch":
            freno = _carpetas_freno(header[0], tool_input, flight, registry_root)
            if freno is not None:
                print(json.dumps({"additionalContext": freno}))
                print(freno, file=sys.stderr)
                return 2
        cell_identity = header
        if header[0] == "lentes_p34":
            row = _registered_cell_for_worktree(flight, Path.cwd(), registry_root)
            if row is not None:
                cell_identity = (header[0], row[0] or header[1], row[1])
                cell_author_model = row[2] if row[0] and row[3] and row[4] else None
                cell_reviewer_family = row[3]
                cell_reviewer_model = row[4] if row[3] else None
    elif flight is not None and header is not None:
        cell_identity = header
    loaded = _load_registry(registry_root)
    if loaded is None:
        return _inactive("agents.json no carga")
    backend_keys, asignaciones = loaded
    model = target["model"]
    if flight is not None and header is not None and header[0] == PUESTO_CO_DESTINO:
        lista = flight.parents[3] / DESTINOS_EQUIPO_RELPATH
        problem = _co_destino_problem(
            tool_name, tool_input, set(siglas_de_destinos(lista).values()), asignaciones
        )
        if problem:
            return _reject_cell_without_receipt(problem, PUESTO_CO_DESTINO, model)
    if cell_identity is not None:
        puesto, _author_family, _celda = cell_identity
        try:
            if puesto == PUESTO_CONSULTA:
                if not isinstance(consulta, tuple) or len(consulta) != 2:
                    return _reject_cell_without_receipt(
                        f"cabecera de consulta mal formada; usa: {CONSULTA_HEADER}",
                        PUESTO_CONSULTA,
                        model,
                    )
                cell_result = _consulta_gate(
                    registry_root,
                    header[1],
                    consulta,
                    model,
                    backend_keys,
                    asignaciones,
                )
            else:
                cell_result = _cell_gate(
                    registry_root,
                    flight,
                    header,
                    cell_identity,
                    target,
                    model,
                    backend_keys,
                    asignaciones,
                    author_model=cell_author_model,
                    reviewer_family=cell_reviewer_family,
                    reviewer_model=cell_reviewer_model,
                    header_reviewer=header_reviewer,
                )
        except Exception as exc:
            if puesto == PUESTO_CONSULTA:
                return _reject_cell_without_receipt(
                    f"verificacion de consulta fallo: {exc}", puesto, model
                )
            return _reject_cell(
                f"verificacion de celda fallo: {exc}",
                puesto,
                model,
                registry_root,
                flight,
            )
        if cell_result is not None:
            return cell_result
    entries = matching_entries(backend_keys, model)
    if flight is None and not entries:
        return _reject("modelo-no-registrado")
    entry_codes = {code for code, entry in backend_keys.items() if entry in entries}
    authorized = table_authorizes(
        asignaciones, entry_codes, cell_identity[0] if cell_identity else None
    )
    if family(model) in STRICT_FAMILIES:
        level = worst_level(entries)
        if level not in {"base", "medio"} and not authorized:
            if flight is not None:
                return _reject("nivel no autorizado")
            denial = _out_of_flight_denial(
                root, target.get("providerInstanceId"), model, entries
            )
            if denial is not None:
                return _reject(denial)
    provider_instance = target.get("providerInstanceId")
    backend = (
        provider_instance.split("_", 1)[0] if isinstance(provider_instance, str) else ""
    )
    if (
        any(
            entry.get("backend") == backend and entry.get("acceso") == "externo_pago"
            for entry in entries
        )
        and not authorized
    ):
        return _reject("acceso-externo-pago")
    print(json.dumps({"additionalContext": "nivel autorizado"}))
    return 0


def main() -> int:
    """Run the hook with one fail-closed boundary around the full flight path."""
    try:
        return _main_impl()
    except Exception as exc:
        return _inactive(f"excepcion no prevista en ruta de vuelo: {exc}")


if __name__ == "__main__":
    raise SystemExit(main())
