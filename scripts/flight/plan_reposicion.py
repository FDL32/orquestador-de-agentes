"""Build a read-only, expiring IM/TR repositioning advisory.

Before: the caller supplies readable registry/backlog/ficha inputs and an
injected reading timestamp; optional quota and status facts are also supplied.
During: read the inputs through the existing flight readers, retry a changing
registry once, and assemble only advisory data and dry-run commands.
After: return JSON-compatible data containing the read timestamp, separate
confirmed liveness from P10 occupation, and never write or authorize anything.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any


try:
    from scripts.flight import (
        check_cell_conformance,
        cola_apta,
        quota_gate,
        resolver_asignacion,
    )
except (
    ModuleNotFoundError
):  # cold-script checker imports this file outside the package root
    import check_cell_conformance
    import cola_apta
    import quota_gate
    import resolver_asignacion


DEFAULT_RETRIES = 1
DEFAULT_TOP_N = 5
EXPIRY_HOURS = 1
NO_AUTH = "NO AUTORIZA NADA"


def _read_json(path: Path) -> Any:
    """Before: ``path`` names a UTF-8 JSON file. During: read and parse it. After: return its value."""
    return json.loads(path.read_text(encoding="utf-8"))


def read_registry_with_retry(
    path: str | Path,
    reader: Callable[[Path], Any] = _read_json,
    retries: int = DEFAULT_RETRIES,
) -> tuple[Any, int]:
    """Before: ``reader`` is a pure registry reader. During: retry boundedly on a changing read. After: return value and retry count."""
    registry = Path(path)
    attempts = 0
    last_value = None
    for attempt in range(retries + 1):
        before_stat = registry.stat()
        before = (before_stat.st_mtime_ns, before_stat.st_size)
        value = reader(registry)
        after_stat = registry.stat()
        after = (after_stat.st_mtime_ns, after_stat.st_size)
        last_value = value
        if before == after or attempt == retries:
            return last_value, attempts
        attempts += 1
    return last_value, attempts


def _quota_state(quota: Any) -> str:
    """Before: quota is optional measured data. During: normalize its status. After: return a fail-closed state."""
    if quota is None:
        return "BLOQUEADO_CUPO"
    if isinstance(quota, dict):
        state = quota.get("estado") or quota.get("status") or quota.get("resultado")
        if state in {"OK", "AVISO", "FREEZE"}:
            return str(state)
        if quota.get("calidad_medida") in {"OK", "FRESH"}:
            return "OK"
        if quota.get("QUOTA_JSON_SCHEMA") == 2:
            accounts = quota.get("accounts")
            rc_info = quota.get("rc_info")
            qualities = {
                entry.get("calidad_medida")
                for entry in accounts or []
                if isinstance(entry, dict)
            }
            if accounts and qualities and qualities <= {"OK", "RESERVA"}:
                return {0: "OK", 3: "AVISO", 4: "FREEZE"}.get(rc_info, "BLOQUEADO_CUPO")
    return "BLOQUEADO_CUPO"


def _live_sessions(registry: Any) -> list[dict[str, Any]]:
    """Before: registry is parsed JSON. During: select active implementation sessions. After: return normalized live entries."""
    sessions = registry.get("sessions", []) if isinstance(registry, dict) else []
    return [
        item
        for item in sessions
        if isinstance(item, dict)
        and item.get("role") == "implantacion"
        and check_cell_conformance.is_activa(item.get("status"))
    ]


def _p10_sessions(registry: Any) -> list[dict[str, Any]]:
    """Before: registry is parsed JSON. During: select explicit unsettled P10 entries. After: return only occupation facts."""
    sessions = registry.get("sessions", []) if isinstance(registry, dict) else []
    return [
        item
        for item in sessions
        if isinstance(item, dict)
        and (item.get("p10") is True or item.get("nivel") == "P10")
        and not item.get("settled", False)
    ]


def _candidates(decisions: list[dict[str, Any]], top_n: int) -> list[dict[str, Any]]:
    """Before: decisions came from ``cola_apta``. During: retain informative rows. After: return defect-bearing top-N candidates."""
    result = []
    for row in decisions:
        if row.get("apta") and not row.get("tiene_brief"):
            result.append(
                {"ticket": row.get("ticket"), "defectos_ficha": ["sin_brief"]}
            )
        elif not row.get("apta"):
            result.append(
                {
                    "ticket": row.get("ticket"),
                    "defectos_ficha": row.get("motivos_no_apta", []) or ["no_apta"],
                }
            )
    return result[:top_n]


def build_plan(
    *,
    registry_path: str | Path,
    backlog_path: str | Path,
    fichas_dir: str | Path | None = None,
    quota: Any = None,
    read_at: str,
    p40_active: bool = False,
    p23_active: bool = False,
    top_n: int = DEFAULT_TOP_N,
    registry_reader: Callable[[Path], Any] = _read_json,
    quota_measure: Callable[[], Any] | None = None,
    assignment: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Before: all paths are readable and ``read_at`` is injected. During: assemble an advisory. After: return a non-authorizing plan."""
    registry, retries = read_registry_with_retry(registry_path, registry_reader)
    live = _live_sessions(registry)
    decisions = cola_apta.cola_apta(backlog_path, registry_path, fichas_dir)
    if quota is None and quota_measure is not None:
        try:
            quota = quota_measure()
        except quota_gate.NoMedidoError:
            quota = None
    quota_status = _quota_state(quota)
    frozen = bool(p40_active or p23_active)
    expiry = datetime.fromisoformat(read_at.replace("Z", "+00:00")) + timedelta(
        hours=EXPIRY_HOURS
    )
    candidates = (
        [] if quota_status == "BLOQUEADO_CUPO" else _candidates(decisions, top_n)
    )
    plan_status = (
        "BLOQUEADO_CUPO"
        if quota_status == "BLOQUEADO_CUPO"
        else ("INFORMATIVO" if frozen else "PLAN")
    )
    if not candidates and plan_status != "BLOQUEADO_CUPO":
        candidates = [{"ticket": None, "defectos_ficha": ["sin candidato"]}]
    assignment_result = None
    if assignment:
        try:
            assignment_result = resolver_asignacion.resolve(
                assignment["asignaciones"],
                assignment["puesto"],
                assignment.get("backend_keys", {}),
            )
        except (
            KeyError,
            TypeError,
            ValueError,
            resolver_asignacion.SinCandidatoError,
        ) as exc:
            assignment_result = {"estado": "NO_RESUELTO", "motivo": str(exc)}
    p10 = _p10_sessions(registry)
    return {
        "read_at": read_at,
        "caduca_at": expiry.isoformat().replace("+00:00", "Z"),
        "estado": plan_status,
        "NO AUTORIZA NADA": True,
        "reintentos_lectura": retries,
        "vivacidad_confirmada": {"sesiones": live, "count": len(live)},
        "ocupacion_P10": {"sesiones": p10, "count": len(p10)},
        "candidatos": candidates,
        "comandos_dry_run": [
            "python scripts/flight/plan_reposicion.py --thread-id <THREAD_ID>"
        ],
        "caducable_por": {"P40": p40_active, "P23": p23_active},
        "asignacion": assignment_result,
    }


def render_markdown(plan: dict[str, Any]) -> str:
    """Before: ``plan`` is build output. During: render an auditable Markdown view. After: return UTF-8 text without side effects."""
    lines = [
        "# Plan de reposición IM/TR (asesor)",
        "",
        f"- Hora de lectura: `{plan['read_at']}`",
        f"- Caduca: `{plan['caduca_at']}`",
        f"- Estado: **{plan['estado']}**",
        f"- {NO_AUTH}",
        f"- Reintentos de lectura: `{plan['reintentos_lectura']}`",
        "",
        "## Vivacidad confirmada",
        f"Sesiones activas confirmadas: `{plan['vivacidad_confirmada']['count']}`.",
        "",
        "## Ocupación P10",
        f"Sesiones ocupando P10: `{plan['ocupacion_P10']['count']}`.",
        "",
        "## Candidatos",
    ]
    lines.extend(
        f"- {candidate.get('ticket') or 'sin candidato'}: {', '.join(candidate['defectos_ficha'])}"
        for candidate in plan["candidatos"]
    )
    lines.extend(
        [
            "",
            "## Comandos DRY-RUN",
            *[f"- `{item}`" for item in plan["comandos_dry_run"]],
            "",
        ]
    )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    """Before: CLI arguments name readable sources. During: measure optional quota and print JSON/MD. After: return process status."""
    parser = argparse.ArgumentParser(description="Asesor read-only de reposición IM/TR")
    parser.add_argument("--registry", required=True)
    parser.add_argument("--backlog", required=True)
    parser.add_argument("--fichas-dir")
    parser.add_argument("--read-at", required=True)
    parser.add_argument("--quota-json")
    parser.add_argument("--flight-dir")
    parser.add_argument("--assignment-json")
    parser.add_argument("--thread-id", default="<THREAD_ID>")
    parser.add_argument("--markdown", action="store_true")
    args = parser.parse_args(argv)
    quota = _read_json(Path(args.quota_json)) if args.quota_json else None
    assignment = (
        _read_json(Path(args.assignment_json)) if args.assignment_json else None
    )
    quota_measure = (
        (lambda: quota_gate.measure(args.flight_dir)) if args.flight_dir else None
    )
    plan = build_plan(
        registry_path=args.registry,
        backlog_path=args.backlog,
        fichas_dir=args.fichas_dir,
        quota=quota,
        read_at=args.read_at,
        quota_measure=quota_measure,
        assignment=assignment,
    )
    print(
        render_markdown(plan)
        if args.markdown
        else json.dumps(plan, ensure_ascii=False, indent=2)
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
