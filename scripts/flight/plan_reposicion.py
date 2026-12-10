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
    from scripts.flight import cola_apta
except (
    ModuleNotFoundError
):  # cold-script checker imports this file outside the package root
    import cola_apta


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
        before = registry.stat().st_mtime_ns
        value = reader(registry)
        after = registry.stat().st_mtime_ns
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
    return "BLOQUEADO_CUPO"


def _live_sessions(registry: Any) -> list[dict[str, Any]]:
    """Before: registry is parsed JSON. During: select active implementation sessions. After: return normalized live entries."""
    sessions = registry.get("sessions", []) if isinstance(registry, dict) else []
    return [
        item
        for item in sessions
        if isinstance(item, dict)
        and item.get("role") in {"implantacion", "im", "tr"}
        and str(item.get("status", "")).casefold() in {"active", "activa", "viva"}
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
) -> dict[str, Any]:
    """Before: all paths are readable and ``read_at`` is injected. During: assemble an advisory. After: return a non-authorizing plan."""
    registry, retries = read_registry_with_retry(registry_path, registry_reader)
    live = _live_sessions(registry)
    decisions = cola_apta.cola_apta(backlog_path, registry_path, fichas_dir)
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
    return {
        "read_at": read_at,
        "caduca_at": expiry.isoformat().replace("+00:00", "Z"),
        "estado": plan_status,
        "NO AUTORIZA NADA": True,
        "reintentos_lectura": retries,
        "vivacidad_confirmada": {"sesiones": live, "count": len(live)},
        "ocupacion_P10": {"sesiones": live, "count": len(live)},
        "candidatos": candidates,
        "comandos_dry_run": [
            "python scripts/flight/plan_reposicion.py --thread-id <THREAD_ID>"
        ],
        "caducable_por": {"P40": p40_active, "P23": p23_active},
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
    parser.add_argument("--markdown", action="store_true")
    args = parser.parse_args(argv)
    quota = _read_json(Path(args.quota_json)) if args.quota_json else None
    plan = build_plan(
        registry_path=args.registry,
        backlog_path=args.backlog,
        fichas_dir=args.fichas_dir,
        quota=quota,
        read_at=args.read_at,
    )
    print(
        render_markdown(plan)
        if args.markdown
        else json.dumps(plan, ensure_ascii=False, indent=2)
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
