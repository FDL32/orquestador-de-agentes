#!/usr/bin/env python3
"""Read and validate the active flight role chain in shadow mode.

Before: callers provide an explicit flight directory or an already-decoded
    roster to the library API.
During: resolve the coordinator alias through ``roster_role_key.py`` and
    validate the V1-V7 invariants without mutating the real flight.
After: return role data, a stable diagnostic tuple, or the documented CLI rc.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import importlib.util
import json
import shutil
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any


_ROLE_KEY_PATH = Path(__file__).resolve().with_name("roster_role_key.py")
_ROLE_KEY_SPEC = importlib.util.spec_from_file_location(
    "_flight_roles_roster_role_key", _ROLE_KEY_PATH
)
if _ROLE_KEY_SPEC is None or _ROLE_KEY_SPEC.loader is None:
    raise ImportError("no se pudo cargar roster_role_key.py")
_ROLE_KEY_MODULE = importlib.util.module_from_spec(_ROLE_KEY_SPEC)
sys.modules[_ROLE_KEY_SPEC.name] = _ROLE_KEY_MODULE
_ROLE_KEY_SPEC.loader.exec_module(_ROLE_KEY_MODULE)
RosterRoleKeyError = _ROLE_KEY_MODULE.RosterRoleKeyError
resolve_orchestrator_role = _ROLE_KEY_MODULE.resolve_orchestrator_role


class RolesError(ValueError):
    """Represent an illegible or incoherent decoded roster.

    Before: library validation has found a structural or invariant failure.
    During: retain the documented rc and stable violation keys.
    After: consumers can fail closed without performing file I/O themselves.
    """

    def __init__(self, rc: int, violations: list[str]):
        super().__init__(", ".join(violations))
        self.rc = rc
        self.violations = violations


def _active_roles(roster: Any) -> Mapping[str, Any]:
    """Return the active-role mapping or raise a structural RolesError.

    Before: ``roster`` is expected to be a decoded mapping.
    During: validate the outer roster and active_roles containers.
    After: return the mapping needed by all pure validation functions.
    """
    if not isinstance(roster, Mapping):
        raise RolesError(2, ["FORMA_INVALIDA"])
    active_roles = roster.get("active_roles")
    if not isinstance(active_roles, Mapping):
        raise RolesError(2, ["FORMA_INVALIDA"])
    return active_roles


def _role_dict(value: Any) -> dict[str, Any] | None:
    """Copy a role mapping when present.

    Before: ``value`` is an arbitrary decoded roster member.
    During: accept mappings and make a shallow dict copy for safe projections.
    After: return a detached role dictionary or ``None`` for no role.
    """
    return dict(value) if isinstance(value, Mapping) else None


def _extract_roles(roster: Any) -> dict[str, dict[str, Any] | None]:
    """Resolve the four public roles and validate required identity fields.

    Before: ``roster`` is a decoded candidate roster.
    During: delegate alias selection to ``roster_role_key`` and inspect the
        canonical supervisor, ancestor, and optional next-role entries.
    After: return detached role dictionaries or raise ``RolesError``.
    """
    active_roles = _active_roles(roster)
    try:
        coordinator_key = resolve_orchestrator_role(active_roles)
    except (RosterRoleKeyError, TypeError) as error:
        if isinstance(error, RosterRoleKeyError):
            raise RolesError(3, ["V7"]) from error
        raise RolesError(2, ["FORMA_INVALIDA"]) from error
    if coordinator_key is None:
        raise RolesError(2, ["FORMA_INVALIDA"])

    relevo = roster.get("relevo")
    if "relevo" in roster and not isinstance(relevo, Mapping):
        raise RolesError(2, ["FORMA_INVALIDA"])
    next_value = relevo.get("siguiente") if isinstance(relevo, Mapping) else None
    roles: dict[str, dict[str, Any] | None] = {
        "coordinadora": _role_dict(active_roles.get(coordinator_key)),
        "supervisora": _role_dict(active_roles.get("supervisor")),
        "ancestro": _role_dict(active_roles.get("ancestro_directo")),
        "siguiente": _role_dict(next_value),
    }
    required = ("coordinadora", "supervisora", "ancestro")
    if any(roles[name] is None for name in required):
        raise RolesError(2, ["FORMA_INVALIDA"])
    if next_value is not None and roles["siguiente"] is None:
        raise RolesError(2, ["FORMA_INVALIDA"])
    for role in roles.values():
        if role is not None and not all(
            isinstance(role.get(field), str) and role[field]
            for field in ("session_code", "threadId")
        ):
            raise RolesError(2, ["FORMA_INVALIDA"])
    return roles


def _seal(generation: Any, roles: Mapping[str, Mapping[str, Any] | None]) -> str:
    """Compute the canonical twelve-character transition seal.

    Before: ``generation`` and the three active role mappings are decoded.
    During: serialize the contract payload with sorted compact JSON and hash it.
    After: return the lowercase hexadecimal SHA-256 prefix.
    """
    payload = {
        "generacion": generation,
        "coordinadora": {
            "threadId": roles["coordinadora"]["threadId"],
            "session_code": roles["coordinadora"]["session_code"],
        },
        "supervisora": {
            "threadId": roles["supervisora"]["threadId"],
            "session_code": roles["supervisora"]["session_code"],
        },
        "ancestro": {
            "threadId": roles["ancestro"]["threadId"],
            "session_code": roles["ancestro"]["session_code"],
        },
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )
    return hashlib.sha256(canonical).hexdigest()[:12]


def _identity_violation(roles: Mapping[str, Mapping[str, Any] | None]) -> bool:
    """Return whether V1 finds a duplicate role identity.

    Before: resolved roles contain the required identity fields.
    During: compare session and thread identities independently.
    After: return ``True`` when either identity namespace collides.
    """
    identities = [roles[name] for name in ("coordinadora", "supervisora", "ancestro")]
    if roles["siguiente"] is not None:
        identities.append(roles["siguiente"])
    pairs = [(role["session_code"], role["threadId"]) for role in identities]
    return len({code for code, _ in pairs}) != len(pairs) or len(
        {thread for _, thread in pairs}
    ) != len(pairs)


def _chain_violations(
    roster: Mapping[str, Any], roles: Mapping[str, Mapping[str, Any] | None]
) -> list[str]:
    """Return V2 and V3 chain violations.

    Before: roster and roles have been structurally decoded.
    During: compare predecessor links and the first context-chain head.
    After: return stable V2a, V2b, and V3 keys as applicable.
    """
    coordinator = roles["coordinadora"]
    supervisor = roles["supervisora"]
    ancestor = roles["ancestro"]
    violations = []
    if supervisor["threadId"] != coordinator.get("predecessor_threadId"):
        violations.append("V2a")
    if ancestor["threadId"] != supervisor.get("predecessor_threadId"):
        violations.append("V2b")
    chain = roster.get("cadena_contexto")
    chain_is_valid = (
        isinstance(chain, list) and bool(chain) and isinstance(chain[0], Mapping)
    )
    chain_violation = not chain_is_valid
    if chain_is_valid and chain[0].get("threadId") != ancestor["threadId"]:
        chain_violation = True
    if chain_violation:
        violations.append("V3")
    return violations


def _state_and_seal_violations(
    roster: Mapping[str, Any], roles: Mapping[str, Mapping[str, Any] | None]
) -> list[str]:
    """Return V4 and V5 violations for the coordinator state.

    Before: the coordinator and optional relevo block are mappings.
    During: enforce legacy/transition state coupling and canonical sealing.
    After: return stable V4/V5 keys as applicable.
    """
    coordinator = roles["coordinadora"]
    state = coordinator.get("estado")
    violations = []
    if state not in {"ACTIVO", "PENDIENTE_ACK", "SALIENTE_MUERTO"}:
        violations.append("V4")
    relevo = roster.get("relevo")
    if not isinstance(relevo, Mapping):
        return violations
    transition = relevo.get("transicion")
    if (state == "PENDIENTE_ACK") != (transition is not None):
        violations.append("V4")
    generation = relevo.get("generacion")
    generation_is_valid = (
        isinstance(generation, int)
        and not isinstance(generation, bool)
        and generation >= 0
    )
    seal_violation = not generation_is_valid
    if generation_is_valid and relevo.get("sello") != _seal(generation, roles):
        seal_violation = True
    if seal_violation:
        violations.append("V5")
    return violations


def _core_violations(roster: Any) -> tuple[dict[str, dict[str, Any] | None], list[str]]:
    """Evaluate V1-V5 and V7 using only decoded roster data.

    Before: ``roster`` is a candidate decoded roster.
    During: check role identity, predecessor links, chain head, state, and seal.
    After: return the resolved roles and stable violation keys.
    """
    roles = _extract_roles(roster)
    violations: list[str] = []
    if _identity_violation(roles):
        violations.append("V1")
    violations.extend(_chain_violations(roster, roles))
    violations.extend(_state_and_seal_violations(roster, roles))
    return roles, list(dict.fromkeys(violations))


def _projection_violation(
    roster: Any, registry: Any, roles: Mapping[str, Mapping[str, Any] | None]
) -> str | None:
    """Measure the independent registry projection V6.

    Before: the roster roles are valid and ``registry`` is decoded or absent.
    During: compare only ``orquestador_activo`` unless a transition is active.
    After: return a stable V6 cause or ``None``.
    """
    relevo = roster.get("relevo")
    if isinstance(relevo, Mapping) and relevo.get("transicion") is not None:
        return None
    if not isinstance(registry, Mapping):
        return "PROYECCION_NO_MEDIDA"
    if registry.get("orquestador_activo") != roles["coordinadora"]["session_code"]:
        return "PROYECCION_PENDIENTE"
    return None


def check_roster(
    roster: Any, registry: Any = None, require_stable: bool = False
) -> tuple[int, list[str]]:
    """Return the documented rc and violations for decoded roster inputs.

    Before: callers provide decoded mappings and, optionally, a decoded registry.
    During: evaluate core invariants, the stability gate, and independent V6.
    After: return ``(rc, violations)`` without reading files or the environment.
    """
    try:
        roles, violations = _core_violations(roster)
    except RolesError as error:
        return error.rc, error.violations
    if violations:
        return 3, violations
    if require_stable and roles["coordinadora"].get("estado") == "PENDIENTE_ACK":
        return 5, ["PENDIENTE_ACK"]
    projection = _projection_violation(roster, registry, roles)
    if projection is not None:
        return 1, [projection]
    return 0, []


def read_roles(roster: Any) -> dict[str, dict[str, Any] | None]:
    """Return the four public roles from a coherent decoded roster.

    Before: callers provide a decoded roster and no path or stream.
    During: validate all core invariants, excluding independent V6 projection.
    After: return detached role dictionaries or raise ``RolesError``.
    """
    try:
        roles, violations = _core_violations(roster)
    except RolesError:
        raise
    if violations:
        raise RolesError(3, violations)
    return roles


def coordinator_code(roster: Any) -> str:
    """Return the coordinator session code from a coherent decoded roster.

    Before: callers provide a decoded roster.
    During: use the same pure core validation as ``read_roles``.
    After: return the coordinator's ``session_code`` or raise ``RolesError``.
    """
    return read_roles(roster)["coordinadora"]["session_code"]


def _read_json(path: Path) -> Any | None:
    """Read one UTF-8 JSON file, accepting an optional BOM.

    Before: ``path`` identifies a roster or registry input.
    During: decode with ``utf-8-sig`` and catch all expected file/JSON errors.
    After: return the decoded value, or ``None`` when it cannot be measured.
    """
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None


def _print_violations(violations: list[str], as_json: bool) -> None:
    """Write stable diagnostics to stderr only.

    Before: a command has a non-zero validation result.
    During: select compact JSON or one readable diagnostic line.
    After: stdout remains reserved for successful role values.
    """
    if as_json:
        print(json.dumps(violations, ensure_ascii=False), file=sys.stderr)
    else:
        print(", ".join(violations), file=sys.stderr)


def _load_flight(flight_dir: Path) -> tuple[Any | None, Any | None]:
    """Load the roster and optional registry for one CLI invocation.

    Before: ``flight_dir`` is an explicit directory supplied by the caller.
    During: read only the two contract files.
    After: return decoded roster and registry values, using ``None`` for errors.
    """
    return (
        _read_json(flight_dir / "flight_roster.json"),
        _read_json(flight_dir / "session_registry.json"),
    )


def _command_get(args: argparse.Namespace) -> int:
    """Implement the pure roster lookup command.

    Before: argparse has supplied a role, optional field, and flight directory.
    During: validate only core invariants and print exactly one role value.
    After: return the documented command rc without consulting V6.
    """
    roster = _read_json(args.flight_dir / "flight_roster.json")
    if roster is None:
        print("ROSTER_ILEGIBLE", file=sys.stderr)
        return 2
    try:
        roles, violations = _core_violations(roster)
    except RolesError as error:
        _print_violations(error.violations, args.json)
        return error.rc
    if violations:
        _print_violations(violations, args.json)
        return 3
    if args.require_stable and roles["coordinadora"].get("estado") == "PENDIENTE_ACK":
        _print_violations(["PENDIENTE_ACK"], args.json)
        return 5
    role = roles[args.role]
    if role is None:
        print("ROL_SIN_TITULAR", file=sys.stderr)
        return 4
    field = args.campo or "threadId"
    if field == "code":
        field = "session_code"
    if field not in {
        "threadId",
        "session_code",
        "estado",
        "since",
        "set_by",
        "predecessor_threadId",
    }:
        print("CAMPO_INVALIDO", file=sys.stderr)
        return 2
    if field not in role:
        print("CAMPO_AUSENTE", file=sys.stderr)
        return 2
    value = role[field]
    print(json.dumps(value, ensure_ascii=False) if args.json else value)
    return 0


def _command_whoami(args: argparse.Namespace) -> int:
    """Implement thread-to-role lookup without V6 coupling.

    Before: argparse has supplied a thread id and explicit flight directory.
    During: validate the core roster and compare the id with all public roles.
    After: print a JSON role/code pair or return a fail-closed rc.
    """
    roster = _read_json(args.flight_dir / "flight_roster.json")
    if roster is None:
        print("ROSTER_ILEGIBLE", file=sys.stderr)
        return 2
    try:
        roles, violations = _core_violations(roster)
    except RolesError as error:
        _print_violations(error.violations, False)
        return error.rc
    if violations:
        _print_violations(violations, False)
        return 3
    for role_name, role in roles.items():
        if role is not None and role.get("threadId") == args.thread_id:
            print(json.dumps({"rol": role_name, "code": role["session_code"]}))
            return 0
    print("HILO_SIN_ROL", file=sys.stderr)
    return 4


def _command_check(args: argparse.Namespace) -> int:
    """Implement full V1-V7 validation for a flight directory.

    Before: the roster and registry paths are explicit command inputs.
    During: decode both files and delegate all invariant decisions to the API.
    After: print violations on stderr and return the highest-precedence rc.
    """
    roster, registry = _load_flight(args.flight_dir)
    if roster is None:
        print("ROSTER_ILEGIBLE", file=sys.stderr)
        return 2
    if args.registry is not None:
        registry = _read_json(args.registry)
    rc, violations = check_roster(roster, registry, args.require_stable)
    if rc != 0:
        _print_violations(violations, args.json)
    elif args.json:
        print(json.dumps([], ensure_ascii=False), file=sys.stderr)
    return rc


def _promote(roster: dict[str, Any], registry: dict[str, Any]) -> None:
    """Compose a next-role promotion in decoded copies only.

    Before: copies contain a coherent roster with ``relevo.siguiente``.
    During: rotate the ternary chain, head, transition block, seal, and V6.
    After: mutate only the supplied in-memory copies for later persistence.
    """
    roles = read_roles(roster)
    next_role = roles["siguiente"]
    if next_role is None:
        raise RolesError(4, ["ROL_SIN_TITULAR"])
    active_roles = roster["active_roles"]
    coordinator_key = resolve_orchestrator_role(active_roles)
    new_coordinator = copy.deepcopy(next_role)
    new_coordinator["predecessor_threadId"] = roles["coordinadora"]["threadId"]
    new_coordinator["estado"] = "ACTIVO"
    active_roles[coordinator_key] = new_coordinator
    active_roles["supervisor"] = copy.deepcopy(roles["coordinadora"])
    active_roles["ancestro_directo"] = copy.deepcopy(roles["supervisora"])
    chain = roster.get("cadena_contexto")
    if not isinstance(chain, list):
        raise RolesError(3, ["V3"])
    chain.insert(
        0,
        {
            "cerrado_por": "flight_roles.rehearsal",
            "hasta": "simulated",
            "session_code": roles["supervisora"]["session_code"],
            "threadId": roles["supervisora"]["threadId"],
        },
    )
    relevo = roster.get("relevo")
    if not isinstance(relevo, dict):
        raise RolesError(2, ["FORMA_INVALIDA"])
    generation = relevo.get("generacion")
    if not isinstance(generation, int) or isinstance(generation, bool):
        raise RolesError(3, ["V5"])
    relevo["generacion"] = generation + 1
    relevo["transicion"] = None
    relevo["siguiente"] = None
    promoted = _extract_roles(roster)
    relevo["sello"] = _seal(relevo["generacion"], promoted)
    registry["orquestador_activo"] = new_coordinator["session_code"]


def _rehearsal(args: argparse.Namespace) -> int:
    """Copy flight inputs and optionally persist an in-copy promotion.

    Before: ``work_dir`` exists, is empty, and is outside ``flight_dir``.
    During: copy both inputs, compose in memory, then write only work copies.
    After: return the worst validation rc while leaving the real flight intact.
    """
    flight_dir = args.flight_dir.resolve()
    work_dir = args.work_dir.resolve()
    try:
        if not work_dir.is_dir() or any(work_dir.iterdir()):
            return 2
        work_dir.relative_to(flight_dir)
        return 2
    except ValueError:
        pass
    except OSError:
        return 2
    roster_path = flight_dir / "flight_roster.json"
    registry_path = flight_dir / "session_registry.json"
    if not roster_path.is_file() or not registry_path.is_file():
        return 2
    try:
        shutil.copy2(roster_path, work_dir / roster_path.name)
        shutil.copy2(registry_path, work_dir / registry_path.name)
        roster = _read_json(work_dir / roster_path.name)
        registry = _read_json(work_dir / registry_path.name)
        if roster is None or not isinstance(registry, dict):
            return 2
        if args.simulate_promotion:
            _promote(roster, registry)
            (work_dir / roster_path.name).write_text(
                json.dumps(roster, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            (work_dir / registry_path.name).write_text(
                json.dumps(registry, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        rc, violations = check_roster(roster, registry, False)
    except (OSError, TypeError, ValueError, RolesError) as error:
        if isinstance(error, RolesError):
            _print_violations(error.violations, False)
            return error.rc
        return 2
    if rc != 0:
        _print_violations(violations, False)
    return rc


def _parser() -> argparse.ArgumentParser:
    """Build the explicit CLI parser.

    Before: no process state is consulted.
    During: define the four documented subcommands and their options.
    After: return an argparse parser requiring ``--flight-dir``.
    """
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="subcommand", required=True)
    get_parser = subparsers.add_parser("get")
    get_parser.add_argument(
        "role", choices=("coordinadora", "supervisora", "ancestro", "siguiente")
    )
    get_parser.add_argument(
        "--campo",
        choices=(
            "code",
            "threadId",
            "estado",
            "since",
            "set_by",
            "predecessor_threadId",
        ),
    )
    get_parser.add_argument("--json", action="store_true")
    get_parser.add_argument("--require-stable", action="store_true")
    get_parser.set_defaults(handler=_command_get)
    whoami_parser = subparsers.add_parser("whoami")
    whoami_parser.add_argument("--thread-id", required=True)
    whoami_parser.set_defaults(handler=_command_whoami)
    check_parser = subparsers.add_parser("check")
    check_parser.add_argument("--registry", type=Path)
    check_parser.add_argument("--require-stable", action="store_true")
    check_parser.add_argument("--json", action="store_true")
    check_parser.set_defaults(handler=_command_check)
    rehearsal_parser = subparsers.add_parser("rehearsal")
    rehearsal_parser.add_argument("--work-dir", required=True, type=Path)
    rehearsal_parser.add_argument("--simulate-promotion", action="store_true")
    rehearsal_parser.set_defaults(handler=_rehearsal)
    for command in subparsers.choices.values():
        command.add_argument("--flight-dir", required=True, type=Path)
    return parser


def main(argv: list[str] | None = None) -> int:
    """Parse one CLI invocation and return its documented exit code.

    Before: argv is explicit or comes from the command line.
    During: dispatch exactly one read-only command handler.
    After: return an integer suitable for ``sys.exit``.
    """
    args = _parser().parse_args(argv)
    return args.handler(args)


if __name__ == "__main__":
    raise SystemExit(main())
