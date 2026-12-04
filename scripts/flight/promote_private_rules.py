"""Compara una fuente privada externa, de solo lectura, contra las reglas
canonicas del repo y propone (sin ejecutar) la promocion existente.

WOT-2026-260d: ficha FICHA_WOT-2026-260d.md. Procedimiento sintetico -- no
lee ni copia reglas privadas reales; solo opera sobre rutas y fixtures que
el llamador declara explicitamente.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path


sys.dont_write_bytecode = True

_MOTOR_ROOT = Path(__file__).resolve().parents[2]
if str(_MOTOR_ROOT) not in sys.path:
    sys.path.insert(0, str(_MOTOR_ROOT))

from bus.redact import redact  # noqa: E402


# Patrones de ruta de fuente prohibidos (260d-05). Mismo espiritu que
# PROTECTED_PATH_PATTERNS de .agent/hooks/guard_paths.py, pero NO se importa
# desde ahi: ese hook valida payloads de tool-call del agente (otra forma de
# entrada), no la ruta de fuente de este script.
FORBIDDEN_SOURCE_PATTERNS: tuple[str, ...] = (
    r"privada",
    r"secrets?",
    r"credentials?",
    r"\.ssh",
    r"\.aws",
    r"\.env",
    r"token",
    r"password",
)

CANONICAL_GLOBS: tuple[str, ...] = (
    "AGENTS.md",
    "PROJECT.md",
    ".agent/rules/common/*.md",
)


@dataclass(frozen=True)
class Candidate:
    """Una regla candidata leida de la fuente privada externa."""

    rule_id: str
    text: str


@dataclass(frozen=True)
class Classification:
    """Veredicto de comparacion de una regla candidata contra el canon."""

    rule_id: str
    estado: str  # "identica" | "divergente" | "faltante"


def assert_safe_source(source: Path, repo_roots: Sequence[Path]) -> None:
    """Rechaza una fuente privada insegura (260d-01, 260d-05).

    Before: `source` es la ruta que el llamador propone como fuente privada
    externa; `repo_roots` son las raices de repo (motor y/o destino) que esa
    fuente NUNCA puede pisar.
    During: resuelve `source` a ruta absoluta y comprueba (a) que no coincide
    ni esta contenida en ninguna de `repo_roots`, (b) que no matchea ningun
    patron de `FORBIDDEN_SOURCE_PATTERNS` (privada/secrets/credentials/etc).
    No hace I/O.
    After: devuelve None si la fuente es segura; lanza `ValueError` con el
    motivo exacto (dentro del repo, o patron prohibido) en caso contrario. No
    hay parametro de bypass: esta funcion no se puede desactivar desde fuera.
    """
    resolved = source.resolve()
    for root in repo_roots:
        root_resolved = root.resolve()
        if resolved == root_resolved or root_resolved in resolved.parents:
            raise ValueError(f"fuente privada debe vivir fuera del repo: {resolved}")
    lowered = str(resolved).lower()
    for pattern in FORBIDDEN_SOURCE_PATTERNS:
        if re.search(pattern, lowered):
            raise ValueError(
                f"ruta de fuente privada prohibida (patron '{pattern}'): {resolved}"
            )


def _normalize(text: str) -> str:
    """Normaliza espacios/blancos sin cambiar el contenido semantico."""
    return "\n".join(line.strip() for line in text.strip().splitlines() if line.strip())


def assert_safe_candidate_path(
    path: Path, source: Path, protected_roots: Sequence[Path]
) -> None:
    """Rechaza una candidata cuyo destino REAL escapa de la fuente (C1, P38).

    Before: `path` es un `*.md` enumerado dentro de `source` (puede ser un
    symlink o un hard link); `source` ya paso `assert_safe_source`;
    `protected_roots` es el conjunto COMPLETO de raices protegidas (motor,
    `--project-root`, `--canonical-root`, `--repo-root`).
    During: resuelve `path` (sigue symlinks) y exige que el resultado siga
    DENTRO de `source` resuelto -- `assert_safe_source` solo mira el
    DIRECTORIO `source`, nunca el destino de cada fichero, asi que un
    symlink interno que apunte fuera de la fuente pasaba desapercibido
    (reproducido en ronda 3 de revision, WOT-2026-260d). Tambien rechaza un
    hard link (`st_nlink > 1`, via `lstat` sobre el propio enlace): un hard
    link no tiene "destino" que resolver, la unica senal observable es el
    contador de enlaces. Ademas comprueba la ruta resuelta contra
    `protected_roots` y `FORBIDDEN_SOURCE_PATTERNS`, por si el symlink
    resuelve dentro de una raiz protegida sin matchear ya el chequeo de
    escape. No toca `guard_paths`.
    After: devuelve None si es segura; lanza `ValueError` con el motivo
    exacto en caso contrario.
    """
    resolved_path = path.resolve()
    resolved_source = source.resolve()
    if (
        resolved_path != resolved_source
        and resolved_source not in resolved_path.parents
    ):
        raise ValueError(
            f"candidata escapa de la fuente privada (symlink externo): "
            f"{path} -> {resolved_path}"
        )
    if path.lstat().st_nlink > 1:
        raise ValueError(f"candidata es un hard link, rechazada: {path}")
    for root in protected_roots:
        root_resolved = root.resolve()
        if resolved_path == root_resolved or root_resolved in resolved_path.parents:
            raise ValueError(
                f"candidata resuelve dentro de una raiz protegida: {resolved_path}"
            )
    lowered = str(resolved_path).lower()
    for pattern in FORBIDDEN_SOURCE_PATTERNS:
        if re.search(pattern, lowered):
            raise ValueError(
                f"ruta de candidata prohibida (patron '{pattern}'): {resolved_path}"
            )


def read_candidates(
    source: Path, protected_roots: Sequence[Path] = ()
) -> list[Candidate]:
    """Lee las reglas candidatas de la fuente privada, solo lectura (260d-01).

    Before: `source` ya paso `assert_safe_source`; `protected_roots` (default
    vacio, retrocompatible) es el conjunto de raices que ninguna candidata
    puede resolver hacia dentro.
    During: enumera `*.md` de `source` (sin recursion), valida cada una con
    `assert_safe_candidate_path` (escape por symlink, hard link, raices
    protegidas, patrones prohibidos) y SOLO ENTONCES lee su contenido. Nunca
    abre `source` en modo escritura ni la modifica.
    After: devuelve la lista de `Candidate` (rule_id = nombre de fichero sin
    extension, text = contenido crudo tal cual esta en disco). Una candidata
    insegura propaga `ValueError` sin leer nada mas.
    """
    candidates: list[Candidate] = []
    for path in sorted(source.glob("*.md")):
        assert_safe_candidate_path(path, source, protected_roots)
        candidates.append(
            Candidate(rule_id=path.stem, text=path.read_text(encoding="utf-8"))
        )
    return candidates


def build_canonical_index(canonical_root: Path) -> dict[str, str]:
    """Indexa las reglas canonicas vigentes por id (260d-02).

    Before: `canonical_root` es la raiz del repo (destino o motor) que
    contiene `AGENTS.md`, `PROJECT.md` y `.agent/rules/common/*.md`.
    During: recorre `CANONICAL_GLOBS` bajo `canonical_root`; un patron sin
    coincidencias no es error.
    After: devuelve un `dict` id -> contenido crudo del fichero canonico.
    """
    index: dict[str, str] = {}
    for pattern in CANONICAL_GLOBS:
        for path in canonical_root.glob(pattern):
            index[path.stem] = path.read_text(encoding="utf-8")
    return index


def classify(
    candidates: list[Candidate], canonical_index: dict[str, str]
) -> list[Classification]:
    """Clasifica cada candidata en identica/divergente/faltante (260d-02).

    Before: `candidates` viene de `read_candidates`; `canonical_index` de
    `build_canonical_index`.
    During: para cada candidata busca su id en `canonical_index`; si no esta,
    es "faltante"; si esta, compara el contenido NORMALIZADO (no el basename
    solo) para decidir "identica" o "divergente".
    After: devuelve una `Classification` por candidata, mismo orden de
    entrada.
    """
    results: list[Classification] = []
    for candidate in candidates:
        canonical_text = canonical_index.get(candidate.rule_id)
        if canonical_text is None:
            estado = "faltante"
        elif _normalize(canonical_text) == _normalize(candidate.text):
            estado = "identica"
        else:
            estado = "divergente"
        results.append(Classification(rule_id=candidate.rule_id, estado=estado))
    return results


def redact_and_persist(candidates: list[Candidate], out_path: Path) -> None:
    """Redacta cada muestra y SOLO DESPUES la persiste (260d-03).

    Before: `candidates` son las reglas candidatas ya leidas; `out_path` es
    donde se guarda el reporte de muestras (fuera de `privada/`, dentro del
    scope del ticket).
    During: construye la lista completa de muestras ya redactadas
    (`bus.redact.redact` por candidata) ANTES de tocar disco; el `write_text`
    final es la UNICA escritura de esta funcion.
    After: `out_path` queda con JSON UTF-8 de `[{rule_id, sample}, ...]`
    donde `sample` nunca contiene el texto crudo sin redactar.
    """
    redacted_samples = [
        {"rule_id": c.rule_id, "sample": redact(c.text)} for c in candidates
    ]
    out_path.write_text(
        json.dumps(redacted_samples, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def build_promotion_command(
    *, obs_id: str, nivel: str, project_root: Path, memory_source: Path | None = None
) -> list[str]:
    """Construye, sin ejecutar, el comando completo de promocion (260d-04).

    Before: `obs_id` es el id promocionable ya decidido (nunca el texto
    privado); `nivel` y `project_root` son los exigidos por
    `reconcile_portable_memory.py --apply`. `memory_source` (por defecto
    `_MOTOR_ROOT`) es el worktree de MEMORIA que `reconcile_portable_memory.py
    --source` espera (un worktree con `archive/observations.*.jsonl`) -- NUNCA
    el directorio de reglas privadas candidatas: ese `--source` de ESTE script
    y el `--source` de la puerta de promocion son conceptos distintos (hallazgo
    de revision, WOT-2026-260d ronda 2).
    During: no hace I/O ni invoca `subprocess`; solo compone la lista de
    argv con TODOS los flags que ese script exige con `--apply`
    (`--source`, `--promote-id`, `--apply`, `--nivel`, `--project-root`).
    After: devuelve la lista de argv lista para que un humano o el
    Orquestador la ejecute; esta funcion nunca la ejecuta ella misma.
    """
    source = memory_source if memory_source is not None else _MOTOR_ROOT
    return [
        sys.executable,
        str(_MOTOR_ROOT / "scripts" / "reconcile_portable_memory.py"),
        "--source",
        str(source),
        "--promote-id",
        obs_id,
        "--apply",
        "--nivel",
        nivel,
        "--project-root",
        str(project_root),
    ]


def assert_out_not_inside_source(out_path: Path, source: Path) -> None:
    """Rechaza un `--out` que escribiria dentro de la fuente privada (260d-01).

    Before: `out_path` es donde el llamador quiere persistir el reporte
    redactado; `source` ya paso `assert_safe_source`.
    During: resuelve ambas rutas y comprueba que `out_path` no coincide ni
    esta contenida en `source` (hallazgo de revision, WOT-2026-260d ronda 2:
    sin esta comprobacion, `--out <fichero-de-source>` sobrescribia una
    candidata leida de la fuente, violando "solo lectura" a nivel de CLI
    aunque `read_candidates` en si misma nunca escriba).
    After: devuelve None si es seguro; lanza `ValueError` en caso contrario.
    """
    resolved_out = out_path.resolve()
    resolved_source = source.resolve()
    if resolved_out == resolved_source or resolved_source in resolved_out.parents:
        raise ValueError(
            f"--out no puede escribir dentro de la fuente privada: {resolved_out}"
        )


def main(argv: list[str] | None = None) -> int:
    """CLI: clasifica una fuente privada sintetica y propone su promocion.

    Before: ningun estado compartido; todos los parametros llegan por argv.
    During: valida la fuente (`assert_safe_source`), lee y clasifica,
    redacta y persiste si se pide `--out`, e imprime el comando de
    promocion propuesto si se pide `--promote-id`/`--nivel`/`--project-root`.
    After: devuelve 0 siempre que la fuente sea segura; una fuente insegura
    propaga `ValueError` (no se intercepta: el llamador debe ver el motivo).
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--canonical-root", required=True, type=Path)
    parser.add_argument("--repo-root", action="append", type=Path, default=[])
    parser.add_argument("--out", type=Path)
    parser.add_argument("--promote-id")
    parser.add_argument("--nivel", choices=("portable-motor", "portable-destino"))
    parser.add_argument("--project-root", type=Path)
    args = parser.parse_args(argv)

    # El canon y el project-root tambien protegen: una fuente privada no
    # puede SER el propio canon ni el workspace destino contra el que se
    # compara o promociona (hallazgo de revision, rondas 2 y 4/cierre).
    protected_roots = [*args.repo_root, _MOTOR_ROOT, args.canonical_root]
    if args.project_root is not None:
        protected_roots.append(args.project_root)
    assert_safe_source(args.source, protected_roots)
    candidates = read_candidates(args.source, protected_roots)
    canonical_index = build_canonical_index(args.canonical_root)
    for item in classify(candidates, canonical_index):
        print(f"{item.rule_id}: {item.estado}")

    if args.out:
        assert_out_not_inside_source(args.out, args.source)
        redact_and_persist(candidates, args.out)
        print(f"[promote_private_rules] muestra redactada escrita en {args.out}")

    if args.promote_id and args.nivel and args.project_root:
        command = build_promotion_command(
            obs_id=args.promote_id,
            nivel=args.nivel,
            project_root=args.project_root,
        )
        print("[promote_private_rules] comando de promocion propuesto (NO ejecutado):")
        print(" ".join(command))

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
