"""Valida y mide el registro JSONL de obligaciones diferidas.

Before: se recibe un registro JSONL y, opcionalmente, las raices de los repositorios.
During: se valida esquema sin mutar datos y se miden solo condiciones deterministas.
After: se devuelven hallazgos estructurados; los errores de lectura son fail-closed.
"""

# ruff: noqa: PERF203, S603, S607

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any


REQUIRED_NEW_FIELDS = (
    "id",
    "que",
    "dueno",
    "condicion_disparo",
    "artefacto_esperado",
    "origen",
    "estado",
    "registrada_por",
    "fecha",
    "condicion_medible",
)
CANONICAL_ESTADOS = {"PENDIENTE", "EN_CURSO", "HECHA", "DESCARTADA"}
# ``ticket:`` repite a proposito el formato de BACKLOG_REF_RE de registrar_od.py; una prueba vigila la paridad.
CONDICION_RE = re.compile(
    r"usuario|push:(?:motor|destino)|fecha:(?P<fecha>\d{4}-\d{2}-\d{2})"
    r"|ticket:[A-Z][A-Za-z0-9]*(?:-[0-9]{4})?-[0-9]+[a-z]{0,2}",
    re.ASCII,
)


class ODReadError(ValueError):
    """El JSONL no puede leerse como una lista de objetos."""


class ODResolveError(ValueError):
    """No existe exactamente un registro candidato."""


def is_new(row: dict[str, Any]) -> bool:
    """Before: ``row`` es una fila JSON.
    During: se comprueba el marcador estructural entero.
    After: solo ``esquema == 2`` se considera entrada nueva.
    """
    return row.get("esquema") == 2


def normalized_state(row: dict[str, Any]) -> str:
    """Before: una fila puede usar el estado legacy ABIERTA.
    During: se normaliza únicamente para lectura.
    After: devuelve el estado canonico o la cadena original en mayusculas.
    """
    state = str(row.get("estado", "")).upper()
    return "PENDIENTE" if state == "ABIERTA" else state


def validate_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Before: ``rows`` contiene filas JSON ya parseadas.
    During: aplica reglas estrictas a esquema 2 y avisos a legacy.
    After: devuelve findings con id, new, level y msg.
    """
    findings: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in rows:
        identifier = str(row.get("id", "<sin-id>"))
        new = is_new(row)

        def add(level: str, message: str, *, row_id=identifier, row_new=new) -> None:
            findings.append(
                {"id": row_id, "new": row_new, "level": level, "msg": message}
            )

        if identifier in seen:
            add("error" if new else "aviso", "id duplicado")
        seen.add(identifier)
        missing = [
            field
            for field in REQUIRED_NEW_FIELDS
            if not str(row.get(field, "")).strip()
        ]
        if missing:
            add("error" if new else "aviso", "faltan campos: " + ", ".join(missing))
        state = str(row.get("estado", "")).upper()
        if state not in CANONICAL_ESTADOS | {"ABIERTA", "RESUELTA"}:
            add(
                "error" if new else "aviso",
                f"estado no reconocido: {state or '<vacio>'}",
            )
        if state == "DESCARTADA" and not str(row.get("motivo", "")).strip():
            add("error" if new else "aviso", "DESCARTADA requiere motivo")
    return findings


def resolve_registro(project_root: Path, flight_dir: Path | None = None) -> Path:
    """Before: ``project_root`` identifica el destino.
    During: busca un único JSONL de obligaciones.
    After: devuelve su ruta o falla cerrado con ``ODResolveError``.
    """
    root = flight_dir or project_root / ".agent" / "runtime" / "flight"
    try:
        candidates = list(root.glob("*/OBLIGACIONES_DIFERIDAS_*.jsonl"))
        if flight_dir is not None:
            candidates += list(root.glob("OBLIGACIONES_DIFERIDAS_*.jsonl"))
    except (OSError, TypeError) as exc:
        raise ODResolveError("registro ilegible") from exc
    candidates = list(dict.fromkeys(candidates))
    if len(candidates) != 1:
        raise ODResolveError("registro ausente o ambiguo")
    return candidates[0]


def read_rows(path: Path) -> list[dict[str, Any]]:
    """Before: ``path`` apunta al JSONL.
    During: parsea todas las líneas no vacias.
    After: devuelve objetos dict; cualquier corrupción produce error fail-closed.
    """
    rows = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise ValueError("fila no objeto")
                rows.append(row)
    except (OSError, UnicodeError, ValueError, json.JSONDecodeError) as exc:
        raise ODReadError("registro ilegible") from exc
    return rows


def condicion_valida(value: Any) -> bool:
    """Before: ``value`` es la ``condicion_medible`` de un alta.
    During: exige una de las cuatro formas que la fase OB sabe tratar.
    After: devuelve si la forma es exacta; no mide si se cumple.
    """
    match = CONDICION_RE.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        return False
    try:
        return not match["fecha"] or bool(dt.date.fromisoformat(match["fecha"]))
    except ValueError:
        return False


def _ticket_vivo(ticket: str, project_root: Path) -> bool:
    """Before: ``project_root`` es el destino.
    During: busca ``ticket`` como segunda celda de una fila de ``backlog.md``.
    After: False tambien si no se puede leer: decide el archivo, como siempre.
    """
    path = project_root / ".agent" / "collaboration" / "backlog.md"
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeError):
        return False
    for line in lines:
        cells = line.split("|")
        if len(cells) < 3 or not line.startswith("|"):
            continue
        if cells[2].strip() == ticket:
            return True
    return False


def ticket_state(ticket: str, project_root: Path) -> str | None:
    """Before: ``project_root`` es el destino con backlog y archivo.
    During: busca el ticket por celda en ambos ficheros y compara sus estados.
    After: devuelve ``vivo``, ``completed``, ``otro``, ``ausente`` o None.
    """
    folder = project_root / ".agent" / "collaboration"
    try:
        live, archived = (
            [
                [cell.strip() for cell in line.split("|")[1:]]
                for line in path.read_text(encoding="utf-8-sig").splitlines()
                if line.startswith("|")
            ]
            for path in (
                folder / "backlog.md",
                folder / "_archive" / "backlog_done.md",
            )
        )
    except (OSError, UnicodeError):
        return None
    if any(cells[1:2] == [ticket] for cells in live):
        return "vivo"
    if not any(ticket in cells[:2] for cells in archived):
        return "ausente"
    states = {tuple(cells[4:5]) for cells in archived if cells[1:2] == [ticket]}
    return "completed" if states == {("completed",)} else "otro"


def _token_done(text: str, token: str) -> bool:
    return (
        re.search(rf"(?<![A-Za-z0-9]){re.escape(token)}(?![A-Za-z0-9])", text)
        is not None
    )


def _ticket_done(ticket: str, roots: tuple[Path, ...]) -> bool | None:
    unreadable = False
    for root in roots:
        try:
            if _token_done(
                (
                    root / ".agent" / "collaboration" / "_archive" / "backlog_done.md"
                ).read_text(encoding="utf-8"),
                ticket,
            ):
                return True
        except (OSError, UnicodeError):
            unreadable = True
    return None if unreadable else False


def _push_done(repo: Path | None) -> bool | None:
    if repo is None:
        return None
    try:
        upstream = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"],
            cwd=repo,
            text=True,
            capture_output=True,
            check=False,
        )
        if upstream.returncode or not upstream.stdout.strip():
            return None
        count = subprocess.run(
            [
                "git",
                "rev-list",
                "--left-right",
                "--count",
                upstream.stdout.strip() + "...HEAD",
            ],
            cwd=repo,
            text=True,
            capture_output=True,
            check=False,
        )
        fields = count.stdout.split()
        return count.returncode == 0 and len(fields) == 2 and fields[1] == "0"
    except OSError:
        return None


def measure_conditions(
    rows: list[dict[str, Any]],
    project_root: Path,
    motor_root: Path,
    repo_roots: dict[str, Path],
) -> tuple[set[str], set[str]]:
    """Before: rows y roots describen el estado observable.
    During: mide ticket y push; un ticket con fila viva en el backlog.md del destino
        no esta hecho aunque el archivo lo mencione; si no esta vivo o no se puede
        leer, decide el archivo. usuario/fecha y condiciones desconocidas quedan sin medir.
    After: devuelve ids cumplidos e ids no medidos, sin tomar decisiones.
    """
    done: set[str] = set()
    unmeasured: set[str] = set()
    for row in rows:
        if normalized_state(row) != "PENDIENTE" or row.get("aplazada_a"):
            continue
        condition = row.get("condicion_medible")
        if (
            not isinstance(condition, str)
            or not condition.strip()
            or condition in {"usuario"}
            or condition.startswith("fecha:")
        ):
            unmeasured.add(str(row.get("id", "<sin-id>")))
            continue
        if condition.startswith("ticket:"):
            token = condition.split(":", 1)[1].strip()
            if not token:
                measured = None
            elif _ticket_vivo(token, project_root):
                measured = False
            else:
                measured = _ticket_done(token, (project_root, motor_root))
        elif condition.startswith("push:"):
            token = condition.split(":", 1)[1].strip()
            measured = _push_done(repo_roots.get(token)) if token else None
        else:
            measured = None
        if measured is True:
            done.add(str(row.get("id", "<sin-id>")))
        elif measured is None:
            unmeasured.add(str(row.get("id", "<sin-id>")))
    return done, unmeasured


def main(argv: list[str] | None = None) -> int:
    """Before: CLI args identify project or explicit record.
    During: resolves, reads and validates the record.
    After: prints report and returns 0/1/2 by contract.
    """
    parser = argparse.ArgumentParser()
    parser.add_argument("--project-root", type=Path, default=Path.cwd())
    parser.add_argument("--registro", type=Path)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        path = args.registro or resolve_registro(args.project_root)
        findings = validate_rows(read_rows(path))
    except (ODReadError, ODResolveError) as exc:
        print(json.dumps({"error": str(exc)}) if args.json else f"ERROR: {exc}")
        return 2
    if args.json:
        print(json.dumps(findings, ensure_ascii=False))
    else:
        for finding in findings:
            print(f"{finding['level'].upper()} {finding['id']}: {finding['msg']}")
    return 1 if any(item["level"] == "error" for item in findings) else 0


if __name__ == "__main__":
    sys.exit(main())
