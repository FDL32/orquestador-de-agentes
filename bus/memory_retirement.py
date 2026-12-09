"""Calculo puro de retiradas derivadas de entradas de memoria.

El archive sigue siendo append-only: este modulo solo deriva el estado que
corresponderia a cada ``id`` a partir de las relaciones declaradas por las
entradas. La lectura del universo compartido es explicita y de solo lectura.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from bus.paired_destination import resolve_paired_destination
from bus.portable_memory_archive import read_archive_observations


L1_PATH = Path(".agent") / "runtime" / "memory" / "observations.jsonl"
_RELATION_FIELDS = (("supersedes", "superseded"), ("refutes", "refuted"))
_LEGACY_RELATION_FIELDS = (
    ("superseded_by", "superseded"),
    ("refuted_by", "refuted"),
)


class MemoryRetirementError(RuntimeError):
    """El universo de memoria no se pudo leer de forma fail-closed."""


@dataclass(frozen=True)
class Retirement:
    """Una retirada seleccionada para un id objetivo."""

    target_id: str
    status: str
    by_id: str

    @property
    def id(self) -> str:
        """Alias legible para el id retirado."""
        return self.target_id


@dataclass
class RetirementResult:
    """Resultado derivado, incluyendo avisos que impiden retiros ambiguos."""

    retired: dict[str, str]
    by_id: dict[str, str]
    overloaded: set[str]
    warnings: list[str]

    @property
    def retirements(self) -> dict[str, Retirement]:
        """Detalle tipado de cada retirada seleccionada."""
        return {
            target_id: Retirement(target_id, status, self.by_id[target_id])
            for target_id, status in self.retired.items()
        }

    @property
    def statuses(self) -> dict[str, str]:
        """Mapa de estados por id, compatible con consumidores simples."""
        return dict(self.retired)

    @property
    def header(self) -> str:
        """Cabecera textual que hace visibles los bloqueos fail-closed."""
        if not self.warnings:
            return "RetirementResult: sin avisos"
        return "RetirementResult\n" + "\n".join(self.warnings)


def _timestamp_key(value: Any) -> tuple[int, datetime | str]:
    """Convertir timestamps validos a una clave ordenable sin lanzar."""
    if not isinstance(value, str):
        return (0, "")
    try:
        return (1, datetime.fromisoformat(value.replace("Z", "+00:00")))
    except ValueError:
        return (0, value)


def _relation_edges(
    entries: Iterable[dict[str, Any]],
) -> list[tuple[str, str, str]]:
    """Extraer aristas ``by_id -> target_id`` de relaciones nuevas y legacy."""
    edges: list[tuple[str, str, str]] = []
    for entry in entries:
        entry_id = entry.get("id")
        if not isinstance(entry_id, str) or not entry_id.strip():
            continue
        for field_name, status in _RELATION_FIELDS:
            targets = entry.get(field_name)
            if not isinstance(targets, list):
                continue
            edges.extend(
                (entry_id, target_id, status)
                for target_id in targets
                if isinstance(target_id, str) and target_id.strip()
            )
        for field_name, status in _LEGACY_RELATION_FIELDS:
            source_id = entry.get(field_name)
            if isinstance(source_id, str) and source_id.strip():
                edges.append((source_id, entry_id, status))
    return edges


def _strongly_connected_components(  # noqa: C901
    nodes: Iterable[str],
    edges: Iterable[tuple[str, str]],
) -> list[set[str]]:
    """Calcular SCCs con Tarjan en O(V+E)."""
    graph: dict[str, list[str]] = {node: [] for node in nodes}
    for source, target in edges:
        graph.setdefault(source, []).append(target)
        graph.setdefault(target, [])

    index = 0
    indices: dict[str, int] = {}
    lowlinks: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    components: list[set[str]] = []

    def visit(node: str) -> None:
        nonlocal index
        indices[node] = index
        lowlinks[node] = index
        index += 1
        stack.append(node)
        on_stack.add(node)

        for target in graph[node]:
            if target not in indices:
                visit(target)
                lowlinks[node] = min(lowlinks[node], lowlinks[target])
            elif target in on_stack:
                lowlinks[node] = min(lowlinks[node], indices[target])

        if lowlinks[node] == indices[node]:
            component: set[str] = set()
            while True:
                member = stack.pop()
                on_stack.remove(member)
                component.add(member)
                if member == node:
                    break
            components.append(component)

    for node in sorted(graph):
        if node not in indices:
            visit(node)
    return components


def _cycle_nodes(
    ids: set[str], edges: list[tuple[str, str, str]]
) -> tuple[set[str], list[str]]:
    """Devolver nodos en ciclos y sus avisos deterministas."""
    directed = [(source, target) for source, target, _status in edges]
    self_loops = {(source, target) for source, target in directed if source == target}
    blocked: set[str] = set()
    warnings: list[str] = []
    for component in _strongly_connected_components(ids, directed):
        if len(component) > 1 or any((node, node) in self_loops for node in component):
            blocked.update(component)
            warnings.append(
                "AVISO: ciclo de retirada detectado (SCC): "
                + ", ".join(sorted(component))
            )
    return blocked, warnings


def _choose_candidate(
    current: tuple[int, tuple[int, datetime | str], str, str] | None,
    candidate: tuple[int, tuple[int, datetime | str], str, str],
) -> tuple[int, tuple[int, datetime | str], str, str]:
    """Elegir por precedencia, timestamp reciente y luego id menor."""
    if current is None:
        return candidate
    current_rank, current_stamp, current_by, _current_status = current
    rank, stamp, by_id, _status = candidate
    if rank != current_rank:
        return candidate if rank > current_rank else current
    if stamp != current_stamp:
        return candidate if stamp > current_stamp else current
    return candidate if by_id < current_by else current


def derive_retirements(entries: Iterable[dict[str, Any]]) -> RetirementResult:
    """Derivar estados de retirada sin mutar ``entries``.

    Before: ``entries`` es un iterable de observaciones con ids estables.
    During: agrupa copias por id, detecta sobrecargas y ciclos Tarjan, y
        selecciona una relacion por objetivo usando la precedencia canonica.
    After: devuelve estados derivados; nunca reescribe entradas ni archives.
    """
    records = [dict(entry) for entry in entries]
    records_by_id: dict[str, list[dict[str, Any]]] = {}
    for record in records:
        record_id = record.get("id")
        if isinstance(record_id, str) and record_id.strip():
            records_by_id.setdefault(record_id, []).append(record)

    overloaded = {
        record_id
        for record_id, copies in records_by_id.items()
        if len({copy.get("signal") for copy in copies}) > 1
    }
    edges = _relation_edges(records)
    known_ids = set(records_by_id)
    cycle_edges = [
        edge for edge in edges if edge[0] in known_ids and edge[1] in known_ids
    ]
    cycle_nodes, cycle_warnings = _cycle_nodes(known_ids, cycle_edges)

    warnings = list(cycle_warnings)
    warnings.extend(
        f"AVISO: id overloaded por signal incoherente: {record_id}"
        for record_id in sorted(overloaded)
    )

    candidates: dict[str, tuple[int, tuple[int, datetime | str], str, str]] = {}
    seen_dangling: set[tuple[str, str, str]] = set()
    for source_id, target_id, status in edges:
        if source_id not in known_ids or target_id not in known_ids:
            dangling = (source_id, target_id, status)
            if dangling not in seen_dangling:
                seen_dangling.add(dangling)
                warnings.append(
                    "AVISO: relacion colgante sin objetivo o by_id en el universo: "
                    f"{source_id} -> {target_id} ({status})"
                )
            continue
        if source_id in overloaded or target_id in overloaded:
            continue
        if source_id in cycle_nodes or target_id in cycle_nodes:
            continue
        rank = 2 if status == "refuted" else 1
        for source_record in records_by_id[source_id]:
            candidate = (
                rank,
                _timestamp_key(source_record.get("timestamp")),
                source_id,
                status,
            )
            candidates[target_id] = _choose_candidate(
                candidates.get(target_id), candidate
            )

    retired = {
        target_id: candidate[3]
        for target_id, candidate in sorted(candidates.items())
        if target_id not in cycle_nodes and target_id not in overloaded
    }
    by_id = {target_id: candidates[target_id][2] for target_id in retired}
    return RetirementResult(
        retired=retired,
        by_id=by_id,
        overloaded=overloaded,
        warnings=warnings,
    )


def _read_l1(root: Path) -> list[dict[str, Any]]:
    """Leer el buffer L1 de una raiz, sin escribir ni omitir JSON roto."""
    path = root / L1_PATH
    if not path.is_file():
        return []
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise MemoryRetirementError(f"{path}: no legible ({exc})") from exc
    entries: list[dict[str, Any]] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError as exc:
            raise MemoryRetirementError(
                f"{path}:{lineno}: JSON invalido ({exc})"
            ) from exc
        if isinstance(record, dict):
            entries.append(record)
    return entries


def load_reference_universe(
    root: Path | None = None, *, l1: str = "both"
) -> list[dict[str, Any]]:
    """Cargar la union de archives y L1 del motor y destino pareado.

    Before: ``root`` es la raiz del motor; ``l1`` es ``both`` para el
        validador o ``active`` para un consumidor que solo necesita esa raiz.
    During: lee todos los archives portables y, segun ``l1``, los buffers L1.
    After: devuelve una lista nueva y nunca muta ni reescribe memoria.
    """
    if l1 not in {"both", "active"}:
        raise ValueError("l1 debe ser 'both' o 'active'")
    motor_root = (root or Path(__file__).resolve().parent.parent).resolve()
    paired = resolve_paired_destination(motor_root)
    roots = [motor_root]
    if paired is not None and paired.resolve() != motor_root:
        roots.append(paired.resolve())

    universe: list[dict[str, Any]] = []
    for current_root in roots:
        universe.extend(read_archive_observations(current_root))
    l1_roots = roots if l1 == "both" else [motor_root]
    for current_root in l1_roots:
        universe.extend(_read_l1(current_root))
    return universe


__all__ = [
    "MemoryRetirementError",
    "Retirement",
    "RetirementResult",
    "derive_retirements",
    "load_reference_universe",
]
