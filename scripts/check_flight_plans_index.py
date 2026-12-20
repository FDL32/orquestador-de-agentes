"""Reconcile the flight-plan registry with the plans present on disk.

Before: ``flight_plans_dir`` points at a destination's flight-plan directory.
During: read ``INDEX.md`` and the ``queued/``/``in_flight/`` directories without
        modifying any artifact, keeping only the last registry row for each plan.
After: return deterministic discrepancies, or report them through the CLI with
       exit status 0 (clean), 1 (discrepancies), or 2 (invalid directory).
"""

from __future__ import annotations

import argparse
import json
import re
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path


_PLAN_ID_RE = re.compile(r"^FP-[A-Za-z0-9][A-Za-z0-9_.-]*")
_PLAN_SUFFIXES = (".json", ".md")


@dataclass(frozen=True)
class Discrepancy:
    """Describe one mismatch between the registry and flight-plan files."""

    kind: str
    key: str
    index_line: int | None
    detail: str

    def render(self) -> str:
        """Render the discrepancy as a short human-readable diagnostic."""
        location = f"INDEX.md:{self.index_line}" if self.index_line else "INDEX.md:-"
        return f"{self.kind}: {self.key} ({location}) - {self.detail}"


def _plan_files(flight_plans_dir: Path, folder: str) -> list[Path]:
    """Return visible JSON/Markdown plans in one known subdirectory."""
    directory = flight_plans_dir / folder
    if not directory.is_dir():
        return []
    return sorted(
        (
            path
            for path in directory.iterdir()
            if path.is_file()
            and not path.name.startswith(".")
            and path.name.endswith(_PLAN_SUFFIXES)
        ),
        key=lambda path: path.name,
    )


def _all_plan_files(flight_plans_dir: Path) -> list[Path]:
    """Return visible plans from the two registry-managed directories."""
    return _plan_files(flight_plans_dir, "queued") + _plan_files(
        flight_plans_dir, "in_flight"
    )


def _read_effective_rows(index_path: Path) -> dict[str, tuple[int, list[str]]]:
    """Read physical Markdown rows and retain the last row for each plan id."""
    effective: dict[str, tuple[int, list[str]]] = {}
    text = index_path.read_text(encoding="utf-8", errors="replace")
    for line_number, line in enumerate(text.splitlines(), start=1):
        stripped = line.lstrip()
        if not stripped.startswith("|"):
            continue
        cells = [cell.strip() for cell in stripped.split("|")[1:]]
        if not cells:
            continue
        first_cell = cells[0]
        if first_cell.endswith(" (*)"):
            first_cell = first_cell[:-4].rstrip()
        match = _PLAN_ID_RE.match(first_cell)
        if match:
            effective[match.group(0)] = (line_number, cells)
    return effective


def find_discrepancies(flight_plans_dir: Path) -> list[Discrepancy]:
    """Find effective VIVO rows without plans and queued JSON plans without rows.

    Before: ``flight_plans_dir`` has already been checked by the caller as a
        directory.
    During: read the registry with replacement decoding and compare it to only
        ``queued/`` and ``in_flight/`` plan files.
    After: return discrepancies sorted by their deterministic discovery order;
        the function never writes to the filesystem.
    """
    index_path = flight_plans_dir / "INDEX.md"
    queued_files = _plan_files(flight_plans_dir, "queued")
    if not index_path.is_file():
        if queued_files:
            return [
                Discrepancy(
                    kind="index_ausente",
                    key="INDEX.md",
                    index_line=None,
                    detail="INDEX.md ausente con planes en queued/",
                )
            ]
        return []

    effective = _read_effective_rows(index_path)
    plan_files = _all_plan_files(flight_plans_dir)
    discrepancies: list[Discrepancy] = []

    for plan_id, (line_number, cells) in effective.items():
        is_vivo = len(cells) >= 3 and cells[2].lstrip().startswith("**VIVO")
        if not is_vivo:
            continue
        has_plan = any(
            path.name.startswith(plan_id) and path.name.endswith(_PLAN_SUFFIXES)
            for path in plan_files
        )
        if not has_plan:
            locations = ", ".join(
                f"{folder}/"
                for folder in ("queued", "in_flight")
                if (flight_plans_dir / folder).is_dir()
            )
            where = locations or "queued/ o in_flight/"
            discrepancies.append(
                Discrepancy(
                    kind="vivo_sin_plan",
                    key=plan_id,
                    index_line=line_number,
                    detail=(
                        f"{plan_id} es VIVO en la linea {line_number} pero no hay "
                        f"plan en {where.rstrip(', ')}"
                    ),
                )
            )

    row_ids = set(effective)
    for plan_path in queued_files:
        if plan_path.suffix != ".json":
            continue
        plan_id = plan_path.stem
        if plan_id not in row_ids:
            discrepancies.append(
                Discrepancy(
                    kind="plan_sin_fila",
                    key=plan_id,
                    index_line=None,
                    detail=f"{plan_path.name} no tiene fila correspondiente en INDEX.md",
                )
            )
    return discrepancies


def _parser() -> argparse.ArgumentParser:
    """Build the read-only CLI parser."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--flight-plans-dir", required=True, type=Path)
    parser.add_argument("--json", action="store_true", dest="as_json")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the reconciliation CLI and return its contract-defined status.

    Before: ``argv`` contains the required flight-plan directory argument.
    During: validate the directory, reconcile it, and emit text or JSON.
    After: return 0 for clean, 1 for discrepancies, and 2 for a missing
        or non-directory target.
    """
    args = _parser().parse_args(argv)
    flight_plans_dir = args.flight_plans_dir
    if not flight_plans_dir.is_dir():
        if args.as_json:
            print(json.dumps({"ok": False, "discrepancies": []}, sort_keys=True))
        else:
            print(f"[FAIL] no existe el directorio: {flight_plans_dir}")
        return 2

    discrepancies = find_discrepancies(flight_plans_dir)
    if args.as_json:
        print(
            json.dumps(
                {
                    "ok": not discrepancies,
                    "discrepancies": [asdict(item) for item in discrepancies],
                },
                ensure_ascii=False,
                sort_keys=True,
            )
        )
    elif discrepancies:
        print("[FAIL] discrepancias en INDEX.md y flight_plans/")
        for discrepancy in discrepancies:
            print(f"- {discrepancy.render()}")
    elif not (flight_plans_dir / "INDEX.md").is_file() and not _plan_files(
        flight_plans_dir, "queued"
    ):
        print("[OK] sin INDEX.md ni planes en queued/ (nada que reconciliar)")
    else:
        print("[OK] INDEX.md y planes reconciliados")
    return 1 if discrepancies else 0


if __name__ == "__main__":
    raise SystemExit(main())
