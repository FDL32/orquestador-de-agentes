#!/usr/bin/env python3
"""Central memory loader: portable archive (UNION) + best local tier.

Single entry point for project memory across the system (bootstrap, review
bridge, compact-context CLI, recall gate).

WHAT IT LOADS, in this order:

  1. PORTABLE ARCHIVE -- `.agent/runtime/memory/archive/observations.*.jsonl`,
     the ONLY memory surface that travels by git (L1/L2/L3 are gitignored).
     Read as the UNION of the MOTOR's archive and the active root's, because
     they are DISJOINT sets and both matter: the motor carries the engineering
     lessons, the destination the topology ones. Measured 2026-08-17: 207 + 135,
     intersection ZERO under five distinct keys.
  2. BEST LOCAL TIER -- L3 profile (`memory_profile.md`), else L2 rules
     (`memory_rules.md`), else raw L1 (`observations.jsonl`).

The old summary of this module said "L3 -> L2 -> L1 fallback hierarchy". That
described the state BEFORE WOT-2026-024r wired the archive in, and it survived
two tickets after becoming false -- a stale docstring on the module every cold
agent's memory flows through. The tier fallback is now step 2 of two, not the
whole design.

Usage:
    from bus.memory_loader import (
        get_bootstrap_context,   # index: archive union + local tier, CAPPED
        get_review_context,      # by domain, UNCAPPED (a review must not lose)
        get_compact_context,     # memory_context.py compact mode, capped by recency
        recall_observations,     # expansion gate: full signals, no truncation
    )

Design:
    - The bootstrap output is an INDEX, not the corpus: entries over
      `_ARCHIVE_SIGNAL_CAP` carry `...[truncated]` plus their `id`, and the
      footer names how many lessons it withheld. Expansion is
      `memory_context.py --recall --query <term>` or `--id <obs-id>`.
    - Caps are per-CALLER, never global: only the arranque index is capped.
      A cap leaking into `get_review_context` cost the Manager 14 of 74 lessons
      while deciding APPROVE/CHANGES.
    - Quota per origin: capping a UNION by global recency lets whichever repo
      was touched last evict the other wholesale. Recency is not relevance.
    - Safe: never raises on missing/corrupted files; returns empty strings. The
      fail-CLOSED barrier for a corrupt archive is `validate_observations
      --strict`, wired in prepush.
"""

from __future__ import annotations

import contextlib
import importlib
import json
import re
import sys
import types
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any


if TYPE_CHECKING:
    from bus.memory_root import MemoryRead


_PROJECT_ROOT_BOOTSTRAP = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT_BOOTSTRAP) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT_BOOTSTRAP))

_RUNTIME_PACKAGE_ROOT = str(_PROJECT_ROOT_BOOTSTRAP / "runtime")
_runtime_pkg = sys.modules.get("runtime")
if _runtime_pkg is None:
    _runtime_pkg = types.ModuleType("runtime")
    _runtime_pkg.__path__ = [_RUNTIME_PACKAGE_ROOT]
    sys.modules["runtime"] = _runtime_pkg
else:
    runtime_paths = list(getattr(_runtime_pkg, "__path__", []))
    if _RUNTIME_PACKAGE_ROOT not in runtime_paths:
        runtime_paths.insert(0, _RUNTIME_PACKAGE_ROOT)
        _runtime_pkg.__path__ = runtime_paths

get_agent_dir = importlib.import_module("runtime.project_root").get_agent_dir

# WOT-2026-057b: resolucion del motor por el link, via `runtime/` y nunca via
# `scripts/` (ver `_resolve_motor_root`). Se carga con el mismo `importlib` que
# `get_agent_dir` porque este modulo se importa antes de que `runtime` sea un
# paquete normal en `sys.path`.
_resolve_motor_root_from_link = importlib.import_module(
    "runtime.motor_link"
).resolve_motor_root

# WOT-2026-024r (A1): the portable archive reader. Imported from `bus/`, never
# from `scripts/reconcile_portable_memory.py` -- that would invert the dependency
# (bus -> scripts) and drag in `--apply` and the "promoted == is in a commit"
# semantics, which belong to reconcile and not to a reader.
from bus.observation_domains import VALID_DOMAINS  # noqa: E402
from bus.portable_memory_archive import (  # noqa: E402
    CorruptArchiveError,
    dedup_key,
    is_lesson,
    read_archive_observations,
)


# Default max observations when falling back to raw L1.
_L1_FALLBACK_LIMIT = 15

# WOT-2026-024r (A2): cap on archive entries handed to `get_compact_context`.
# `SessionStart` can inject that string through its bounded context channel, so
# an uncapped archive would land 30x the previous payload at startup or resume.
#
# SWEEP (snapshot 2026-08-03, archive of 175 entries; the numbers are EVIDENCE,
# the invariant is "bounded", not any particular figure):
#     cap  10 ->  3046 chars (~760 tokens)
#     cap  25 ->  7375 chars (~1840 tokens)
#     cap  50 -> 14831 chars (~3700 tokens)
#     cap 100 -> 29490 chars (~7370 tokens)
#     cap 175 -> 49526 chars (~12380 tokens)  <- uncapped today
# The cost is LINEAR (~74 chars/entry): there is no plateau and therefore no
# optimum to discover. Picking a cap is choosing a token budget, not tuning a
# threshold -- which is why this is a knob and not a contract. 50 buys ~3700
# tokens, roughly a third of today's archive and the NEWEST third, which is
# what a compaction needs. Below the cap nothing is dropped.
_COMPACT_ARCHIVE_CAP = 50

# WOT-2026-057a. Projection cap for archive index lines, and the marker that
# makes the cut VISIBLE. The marker is the load-bearing half: the previous code
# cut at 200 with no marker, so a decapitated lesson looked exactly like a short
# one and the agent had no way to know 79% of the corpus was missing.
#
# The number is a token budget, not a tuned threshold -- there is no plateau to
# discover (cost is linear in corpus size) and no cap survives growth of ~52
# entries/month. Measured on the 207-entry corpus (2026-08-17):
#     cap  200 ->  40.951 chars (~10.2k tok)   <- previous value, silent
#     cap  320 ->  63.000 chars (~15.8k tok)   <- here
#     cap  600 -> 105.886 chars (~26.5k tok)
#     uncapped -> 194.982 chars (~48.7k tok)
# 320 clears the median first sentence (where a BLUF-written rule states itself)
# without pretending to deliver the lesson. The invariant is "bounded AND
# marked", never any particular figure.
_ARCHIVE_SIGNAL_CAP = 320
_TRUNCATION_MARKER = "...[truncated]"

# WOT-2026-057a. Cardinality cap for the bootstrap index.
#
# This one exists because the union fix CREATED the problem it caps: reading the
# motor as well as the destination took the corpus from 135 to 342 entries and
# the bootstrap from ~5.2k to ~28.7k tokens. Curing blindness by causing an
# overflow is not a cure, it is a relocation -- and the corpus grows ~52
# entries/month, so this is structural, not a one-off.
#
# Measured at 410 chars/line (320 signal + timestamp/topic/id overhead):
#     cap  60 -> ~24.600 chars (~6.1k tok)   <- here
#     cap 120 -> ~49.200 chars (~12.3k tok)
#     uncapped (342 today) -> ~140.000 chars (~35k tok)
#
# 60 newest lessons is what an arranque can carry without crowding out the work.
# The remainder is NOT lost: it stays reachable through `--recall`, which is why
# the index names how many it withheld. The invariant is "bounded AND declared";
# the figure is a budget, and it will need revisiting as the corpus grows.
_BOOTSTRAP_INDEX_CAP = 60

# WOT-2026-057b. Presupuesto en BYTES para `get_review_context`.
#
# La union dejo el review SIN capar a proposito: "un review decide
# APPROVE/CHANGES y no puede perder lecciones", y un cap por CARDINALIDAD ya le
# costo 14 de 74 en su momento. El invariante es correcto; la consecuencia no se
# midio. Medido 2026-08-17 en la ruta productiva:
#     render_loader_rules('code') -> 126.049 chars ~31.512 tok
# o sea ~31.5k tokens antes de que el Manager vea una linea de diff, creciendo
# ~103 entradas/mes. Y contradecia el argumento de este mismo modulo: "curar la
# ceguera causando un desbordamiento no es una cura, es una reubicacion".
#
# La distincion que resuelve la tension: "no puede PERDER lecciones" NO es lo
# mismo que "no puede tener PRESUPUESTO". Se descartan lineas ENTERAS y se
# NOMBRAN -- el patron de `_print_recall` --, nunca un recorte mudo. 40.000
# chars (~10k tok) caben en un prompt de review dejando margen para el diff,
# que es lo que el Manager viene a leer.
_REVIEW_BYTE_BUDGET = 40000


# --- Paths (computed lazily for testability) ---

#: WOT-2026-057c. Raiz de lectura decidida por el llamante (gancho o CLI), o
#: ``None``: se lee la activa, como siempre. Solo la escribe `reading_memory`.
_memory_read: MemoryRead | None = None


@contextlib.contextmanager
def reading_memory(memory_read: MemoryRead) -> Iterator[None]:
    """Leer la memoria de ``memory_read.read`` SOLO durante el bloque.

    WOT-2026-057c. No se hace cambiando ``AGENT_PROJECT_ROOT``: esa raiz decide
    tambien el enlace con el motor, el work_plan y los roles, y el enlace del
    destino vivo puede nombrar OTRO checkout del motor.

    Before: ``memory_read`` sale de ``bus.memory_root.resolve_memory_read`` o
        nombra una raiz elegida a mano.
    During: fija la raiz de lectura del proceso; anidable.
    After: restaura la anterior, tambien si el bloque lanza.
    """
    global _memory_read
    previous = _memory_read
    _memory_read = memory_read
    try:
        yield
    finally:
        _memory_read = previous


def current_memory_read() -> MemoryRead | None:
    """Raiz de lectura en vigor, o ``None`` si nadie la ha fijado."""
    return _memory_read


def _redirected_read() -> MemoryRead | None:
    """La raiz de lectura en vigor, solo si difiere de la configurada."""
    if _memory_read is not None and _memory_read.redirected:
        return _memory_read
    return None


def _get_memory_dir() -> Path:
    """Get the memory directory path.

    Before: Requires get_agent_dir() to be available.
    During: Computes path lazily each call (no caching) so tests can patch.
    After: Returns Path to .agent/runtime/memory/, of the live destination
        checkout when `reading_memory` redirects the read (WOT-2026-057c).
    """
    redirected = _redirected_read()
    if redirected is not None:
        return redirected.read / ".agent" / "runtime" / "memory"
    return get_agent_dir() / "runtime" / "memory"


def _get_observations_file() -> Path:
    """Get path to observations.jsonl."""
    return _get_memory_dir() / "observations.jsonl"


def _get_rules_file() -> Path:
    """Get path to memory_rules.md (L2)."""
    return _get_memory_dir() / "memory_rules.md"


def _get_profile_file() -> Path:
    """Get path to memory_profile.md (L3)."""
    return _get_memory_dir() / "memory_profile.md"


# --- Internal helpers ---


def _try_read_file(path: Path) -> str:
    """Read a text file safely, returning empty string on any error.

    Before: path must be a Path object.
    During: Reads the file with UTF-8 encoding, catching IOErrors.
    After: Returns file content as string, or '' if file missing/unreadable.
    """
    try:
        if path.exists():
            return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        pass
    return ""


def _read_observations(limit: int = _L1_FALLBACK_LIMIT) -> list[dict[str, Any]]:
    """Read the last N observations from observations.jsonl.

    Before: Requires observations.jsonl to exist (or returns empty list).
    During: Parses JSONL lines, keeping only valid dict entries.
            Reads from the end of the file to get the most recent entries.
    After: Returns a list of up to ``limit`` observation dicts, newest first.
           ``limit <= 0`` means unlimited (the whole file).
    """
    obs_file = _get_observations_file()
    if not obs_file.exists():
        return []

    try:
        text = obs_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []

    lines = text.splitlines()
    # Read from end to collect the most recent entries
    observations: list[dict[str, Any]] = []
    for line in reversed(lines):
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
            if isinstance(entry, dict):
                observations.append(entry)
                # limit <= 0 means unlimited (read the whole file)
                if limit > 0 and len(observations) >= limit:
                    break
        except json.JSONDecodeError:
            continue

    return observations


def _format_observations_as_text(observations: list[dict[str, Any]]) -> str:
    """Format a list of observation dicts as a markdown bullet list.

    Before: Requires a list of observation dicts (may be empty).
    During: Formats each entry as a bullet with timestamp, topic, signal, source.
    After: Returns a markdown string, or empty string if list is empty.
    """
    if not observations:
        return ""

    lines = [
        "# Raw Observations (L1 fallback)",
        "",
        f"Most recent {len(observations)} observations:",
        "",
    ]
    for obs in observations:
        ts = str(obs.get("timestamp") or "")[:19]
        topic = obs.get("topic", "general")
        signal = str(obs.get("signal") or "")[:200]
        source = obs.get("source", "unknown")
        lines.append(f"- [{ts}] **{topic}**: {signal} ({source})")

    return "\n".join(lines)


def _get_repo_root() -> Path:
    """Repo root that owns the portable archive.

    Derived from ``_get_memory_dir()`` (``<root>/.agent/runtime/memory``) rather
    than from ``get_agent_dir()`` so that any caller which redirects the memory
    dir -- as the existing tests do -- also redirects the archive. Resolving the
    root independently would let a test that patched only the memory dir still
    read the REAL motor archive: an isolation leak that turns a hermetic test
    into one that silently depends on this machine's memory.
    """
    return _get_memory_dir().parent.parent.parent


def _resolve_motor_root() -> Path | None:
    """Root of the MOTOR repo, or ``None`` when it cannot be resolved.

    WOT-2026-057a. Deliberately does NOT consult ``AGENT_PROJECT_ROOT``, and
    that omission is the whole point of this function.

    Measured 2026-08-17: without that env var the loader already resolved to the
    motor and read all 207 lessons -- from the motor AND with the cwd in the
    destination. The 135-vs-207 defect appeared ONLY when the var was set to the
    destination, which is the CANONICAL way to operate per AGENTS.md
    ("el motor se invoca siempre con esta variable apuntando al workspace_activo").

    So the defect was never a broken reader: it is a COLLISION OF CONTRACTS.
    ``AGENT_PROJECT_ROOT`` answers "where does the OPERATIONAL STATE live"; the
    archive asks "where does the PORTABLE MEMORY live". Two different questions,
    one variable. The first draft of this fix put that var FIRST in the
    precedence chain -- it reproduced the very cause it meant to remove.

    There is deliberately NO ``__file__`` fallback, and that omission is load
    bearing too. ``__file__`` always points at THIS machine's motor, so a test
    that redirects only the memory dir -- which is exactly what the ``wired``
    fixture does on purpose, documenting that patching ``_get_repo_root`` would
    be "REDUNDANTE" -- would silently read the real 207-entry archive. That is
    the isolation leak ``_get_repo_root``'s own docstring warns about, and
    measured on the first draft of this fix it turned 11 hermetic tests red by
    feeding them this machine's memory. Resolution therefore hangs off the
    ACTIVE root only: redirect the root and the motor lookup follows.

    Before: no state required; the link file may be absent.
    During: reads ``motor_destination_link.json`` via ``resolve_motor_link``,
        anchored at the ACTIVE root. No writes.
    After: returns an existing directory or ``None`` when there is no link --
        in which case the active root already IS the motor (running from it) or
        the motor is genuinely unreachable, and the caller degrades to the local
        archive. Never raises.
    """
    try:
        # `runtime.motor_link`, NUNCA `scripts.destination_context`: `bus/` no
        # puede importar de `scripts/` -- frontera cableada en
        # `tests/test_bus_boundary.py`, con un segundo test que ademas bloquea
        # la evasion por `importlib`. La primera version de este fix cruzo esa
        # frontera y la suite canonica la caso, correctamente.
        #
        # Y el helper correcto YA EXISTIA: `runtime/motor_link.py` se declara
        # "single point of truth for external-motor topology resolution", es
        # puro y devuelve `None` si no hay link. Importar de `scripts/` no solo
        # rompia la frontera: duplicaba logica ya escrita.
        # WOT-2026-057c: con la lectura desviada al destino vivo, el motor sale
        # del enlace de la raiz CONFIGURADA; el del vivo puede nombrar otro.
        redirected = _redirected_read()
        candidate = _resolve_motor_root_from_link(
            _get_repo_root() if redirected is None else redirected.configured
        )
        if candidate is not None and candidate.is_dir():
            return candidate
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def _read_portable_archive() -> list[dict[str, Any]]:
    """Portable archive entries from the MOTOR **and** the active root.

    WOT-2026-024r (A1): the tracked archive is the only memory surface that
    travels by git. Reading it is what turns it from write-only into memory.

    WOT-2026-057a: A1 wired the archive to bootstrap but resolved it from the
    ACTIVE root, so operating a destination (the canonical mode) showed the
    destination's 135 entries and NONE of the motor's 207 -- measured
    intersection ZERO under five distinct keys, including the repo's own
    ``dedup_key``. A1 fixed "memory written and never read" and landed pointing
    at the wrong repo.

    The union is the CONTRACT, not an option. The destination holds 14 lessons
    that exist nowhere else, and they are precisely the motor/destination
    TOPOLOGY ones (where the backlog lives, where the canonical last-run lives)
    -- the lessons an agent working IN the destination needs most. Reading only
    the motor would hide them, which is why the barrier test has two prongs.

    Precedence is per ENTRY and the ACTIVE root wins, same rule A1 already uses
    everywhere else: a local copy may have been edited after being archived.

    Fail-safe by contract of this module ("never raises"): a corrupt archive
    degrades the context instead of breaking every caller of the loader
    (bootstrap, review bridge, compact-context CLI). The fail-CLOSED barrier for a
    corrupt archive is ``validate_observations --strict``, wired in prepush.
    """

    def _safe_read(root: Path | None) -> list[dict[str, Any]]:
        if root is None:
            return []
        try:
            return read_archive_observations(root)
        except (CorruptArchiveError, OSError, ValueError):
            return []

    active_root = _get_repo_root()
    active = _safe_read(active_root)

    motor_root = _resolve_motor_root()
    # In code-only mode there is no external destination: the active surface
    # is the motor. With an external link, the active surface is the destino.
    # Preserve the historical ``local`` tag for an external active root; the
    # formatter presents it canonically as ``destino``.
    active_origin = (
        "local" if motor_root is not None and motor_root != active_root else "motor"
    )
    if motor_root is None or motor_root == active_root:
        return [{**entry, "_origin": active_origin} for entry in active]

    motor = _safe_read(motor_root)
    if not motor:
        return [{**entry, "_origin": active_origin} for entry in active]
    if active:
        seen = {dedup_key(entry) for entry in active}
        motor = [e for e in motor if dedup_key(e) not in seen]
    if not motor:
        return [{**entry, "_origin": active_origin} for entry in active]

    # Tag provenance so the index can reserve a quota per origin. Without it the
    # cap is a global recency race and whichever repo was touched last evicts
    # the other wholesale -- see `_cap_preserving_origins`. Copies are shallow
    # on purpose: entries are read-only here and the tag must not reach disk.
    return [{**entry, "_origin": "local"} for entry in active] + [
        {**entry, "_origin": "motor"} for entry in motor
    ]


def _sorted_newest_first(
    observations: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Entries newest-first. A missing ``timestamp`` sorts last, never first."""
    return sorted(
        observations,
        key=lambda obs: str(obs.get("timestamp") or ""),
        reverse=True,
    )


def _cap_by_recency(
    observations: list[dict[str, Any]], cap: int
) -> list[dict[str, Any]]:
    """The ``cap`` newest entries, or all of them when under the cap.

    WOT-2026-024r (A2). Bounds what `get_compact_context` hands to the
    compact mode of `memory_context.py`; SessionStart uses the separately
    bounded `get_session_index` channel. Sorting is explicit rather than
    assumed: the archive arrives in file-and-line order (oldest first), so
    slicing without sorting would keep the OLDEST entries -- the exact opposite
    of what a compaction needs.

    Before: ``observations`` may be in any order; ``cap`` is a positive int.
    During: sorts by ``timestamp`` descending; a missing timestamp sorts last
        (empty string) and never jumps ahead of a dated entry.
    After: returns at most ``cap`` entries, newest first. Never raises.
    """
    if len(observations) <= cap:
        return observations
    return sorted(
        observations,
        key=lambda obs: str(obs.get("timestamp") or ""),
        reverse=True,
    )[:cap]


def _cap_preserving_origins(
    observations: list[dict[str, Any]], cap: int
) -> list[dict[str, Any]]:
    """Cap the index WITHOUT letting one origin evict the other.

    WOT-2026-057a. Capping the UNION by global recency treats two corpora as if
    they were one, and they are not. Measured 2026-08-17: the destination's
    archive ends 2026-07-31 while the motor's runs to 2026-08-16, so a plain
    recency cap of 60 yielded 55 motor / 5 destination -- and the destination's
    exclusive lessons are the motor/destination TOPOLOGY ones, precisely what an
    agent operating THERE needs. Fixing one blindness by creating the mirror
    blindness is not a fix.

    Worse, the split was an accident of the calendar: whichever repo happens to
    be active wins, and nothing guarantees the other is represented. Reserving a
    quota turns that accident into an invariant.

    Recency is NOT relevance. Within each origin recency is a reasonable proxy;
    across origins it is just "which repo was touched last".

    Before: ``observations`` carries ``_origin`` on entries the union tagged;
        ``cap`` is positive.
    During: pure list ops. Splits by origin, gives each half of the cap (or all
        it has, redistributing the remainder to the other), then re-sorts the
        merged result newest-first. No I/O.
    After: at most ``cap`` entries, each origin represented in proportion to
        what it can fill. Falls back to plain recency when only one origin is
        present. EVERY exit is filtered and newest-first (ronda 4 #54: the
        `len <= cap` exits used to return the input untouched -- unsorted and
        with the templates the filter exists to drop, so the output was not
        monotonic in ``cap``).
    """

    # Las plantillas autogeneradas no compiten por el indice. Medido sobre el
    # corpus real (2026-08-17): de las 135 entradas del destino, 116 son
    # plantillas del paso `observations:` del cierre ("Decisiones
    # arquitectonicas documentadas en X") y solo 19 son lecciones. Al ser mas
    # RECIENTES ocupaban 25 de las 30 plazas de la cuota y dejaban fuera 14 de
    # las 19 lecciones reales: el arranque gastaba su presupuesto en ruido con
    # schema valido. `is_lesson` ya filtra por PROVENIENCIA en la puerta de
    # recall; aqui se aplica donde faltaba. No borra nada -- las plantillas
    # siguen en el archive y siguen alcanzables por `--recall`.
    groups: dict[str, list[dict[str, Any]]] = {}
    for obs in observations:
        groups.setdefault(str(obs.get("_origin") or "local"), []).append(obs)

    # El filtro de plantillas se aplica DENTRO de cada origen, nunca antes de
    # agrupar. Medido en el bucle L917: filtrando primero, un origen cuyas
    # entradas fuesen TODAS plantillas se vaciaba ENTERO antes de que la cuota
    # -- el mecanismo que existe justo para impedirlo -- llegara a protegerlo:
    #     local=80 plantillas + motor=80 lecciones, cap=60 -> {'motor': 60}
    # Es la ceguera D1 con el signo invertido. Y no es hipotetica: el paso
    # `observations:` del cierre genera plantillas AUTOMATICAMENTE mientras las
    # lecciones se escriben a mano, asi que la ratio de un destino tiende
    # monotonamente hacia las plantillas.
    #
    # El `or entries` de cada grupo es la guarda: un origen sin lecciones
    # conserva sus plantillas en vez de desaparecer. Mejor una plantilla visible
    # que un origen invisible -- lo segundo es indistinguible de "no existe".
    groups = {
        name: ([obs for obs in entries if is_lesson(obs)] or entries)
        for name, entries in groups.items()
    }

    if not groups:
        return []

    if len(groups) < 2:
        return _sorted_newest_first(next(iter(groups.values())))[:cap]

    flat = [obs for entries in groups.values() for obs in entries]
    if len(flat) <= cap:
        return _sorted_newest_first(flat)

    share = cap // len(groups)
    picked: list[dict[str, Any]] = []
    ranked: dict[str, list[dict[str, Any]]] = {}
    for name, entries in groups.items():
        # Ordenar EXPLICITAMENTE, no via `_cap_by_recency(entries, len(entries))`:
        # esa funcion devuelve la lista INTACTA cuando `cap >= len`, asi que
        # usarla para ordenar es un no-op silencioso. Medido en el bucle L915:
        # la cuota salia 30/30 correcta y elegia las 30 entradas MAS ANTIGUAS de
        # cada origen -- reparto correcto sobre la seleccion equivocada.
        ranked[name] = _sorted_newest_first(entries)
        take = min(share, len(entries))
        picked.extend(ranked[name][:take])

    # Redistribute unused quota to origins that still have entries left.
    remaining = cap - len(picked)
    if remaining > 0:
        for entries in ranked.values():
            already = min(share, len(entries))
            extra = entries[already : already + remaining]
            picked.extend(extra)
            remaining -= len(extra)
            if remaining <= 0:
                break

    return _sorted_newest_first(picked)[:cap]


def _build_header_line(
    total: int,
    shown: int,
    origin_breakdown: dict[str, int] | None = None,
) -> list[str]:
    """Build the header lines for the archive index.

    WOT-2026-112a (D1b): the header names both surfaces (motor / destino) with
    their per-origin counts, states the union invariant, and emits an explicit
    warning when ``AGENT_PROJECT_ROOT`` is not set and the destination surface
    is absent (code-only mode). The warning is informational, not a gate.

    Before: ``total`` is the number of lessons that travel, ``shown`` is how
        many are visible in the index; ``origin_breakdown`` is optional.
    During: pure formatting, no I/O, no env lookups inside the function itself.
    After: returns 3..4 markdown lines (the header lines only, no the "#
        Portable Memory" title).
    """
    parts: list[str] = []
    if origin_breakdown is not None:
        motor_count = origin_breakdown.get("motor", 0)
        destino_count = origin_breakdown.get("destino", 0)
        # State the union invariant: the total is a UNION deduplicated, not a
        # simple sum. The sum of both surfaces BEFORE dedup; the total printed
        # is what actually exists after dedup.
        parts.append(
            f"{total} lesson(s) travel with this repo (UNION deduplicated; "
            f"motor={motor_count}, destino={destino_count}); "
            f"showing the {shown} newest."
        )
    else:
        parts.append(
            f"{total} lesson(s) travel with this repo; showing the {shown} newest."
        )

    # Warn (not gate) when AGENT_PROJECT_ROOT is not set and the destination
    # surface is absent: the active root is the only surface loaded (code-only
    # mode). A cold agent reading only one archive may be blind to half the
    # memory; this lets it detect the gap without blocking.
    import os

    warning_lines: list[str] = []
    if (
        origin_breakdown is not None
        and not os.environ.get("AGENT_PROJECT_ROOT")
        and origin_breakdown.get("destino", 0) == 0
    ):
        # No motor-tagged entries and no AGENT_PROJECT_ROOT means the active
        # root is the only surface (it IS the motor). The destination archive
        # is not loaded.
        warning_lines.append(
            "WARNING: AGENT_PROJECT_ROOT is not set and the destination "
            "surface is absent (code-only mode). Some memory may be "
            "unavailable. Set AGENT_PROJECT_ROOT to the active project "
            "root to load the full memory union."
        )

    return parts + warning_lines


def _format_archive_as_text(
    observations: list[dict[str, Any]],
    cap: int | None = None,
    total_override: int | None = None,
) -> str:
    """Format archive entries as a markdown INDEX, honest about being one.

    ``cap`` is opt-in and is applied by the caller that owns the cardinality
    budget. It used to live
    inside this function, and that was wrong in a way only measurable from the
    consumers: `get_review_context` inherited it, so a domain with 74 lessons
    emitted 60 and the Manager decided APPROVE/CHANGES missing 14 -- the OLDEST
    ones by recency, which are exactly the sedimented scars that exist to veto
    reincidence. A degraded review approves work that should have been rejected,
    and that gets committed. An arranque budget has no authority over a review.

    ``total_override`` exists when a caller needs to report the size of a
    larger source corpus. The compact caller passes that full corpus together
    with its cap, so the omitted family set remains enumerable here.

    WOT-2026-057a. This projection used to truncate to 200 chars silently and
    print ``source_ticket or id``. Both halves were wrong, and measured:

    - The write contract sets NO length limit (``ap-schema.md``, and
      ``validate_observations`` has no length check), and the corpus complies:
      median signal 877 chars, max 3533. Cutting at 200 dropped 79% of the
      corpus, left 118 of 197 signals severed MID-WORD, and buried the operative
      rule of 82 entries past the cut. ``memory_consolidate`` marks its own cuts
      with ``...[truncated]`` precisely so a reader knows more exists; this
      reader did not, so a decapitated lesson was indistinguishable from a short
      one.
    - ``source_ticket`` is populated in 207/207 entries, so the ``or`` ALWAYS
      won and the ``id`` was never printed -- making expansion by ``id``
      impossible for every entry that had one (197 of 207).

    The fix is not "raise the cap": the full corpus is ~48.7k tokens and grows
    ~52 entries/month, so any fixed number is an expiry date. Instead this stays
    an index and says so, carrying the ``id`` that ``--recall`` needs to expand.

    WOT-2026-045f: entries with ``status`` ``refuted``/``superseded`` are
    split out BEFORE capping, never compete for the ``cap`` slots a vigent
    entry would otherwise take, and are rendered in their own section with a
    visible prefix. An entry with no ``status`` field is "active" by the
    absence default (the ~185 pre-existing entries have none and must keep
    behaving exactly as before). DESIGN_REVIEW (3 lenses, loop-id
    EXPLORATORY-vigencia-schema-045f, 3/3 convergence): annotating alone
    leaves the entry competing for rank (not falsifiable against the DoD's
    MUTATION); demoting alone loses visible traceability. Both together is
    the only shape where "never reaches bootstrap with the same rank as an
    active entry" is a testable position claim, not a label on an otherwise
    identical line.

    WOT-2026-112a (D1b): the header names both surfaces (motor / destino) with
    their per-origin counts and emits an explicit warning when
    ``AGENT_PROJECT_ROOT`` is not set and the destination surface is absent
    (code-only mode). The warning is informational, not a gate.

    Before: ``observations`` may be empty.
    During: pure formatting, no I/O.
    After: returns markdown, or ``""``. Truncated entries carry both the marker
        and their ``id``; entries under the cap are emitted whole. Refuted or
        superseded entries never occupy a ``shown`` slot; they are listed
        after the main index, each prefixed with its status marker.
        The header declares the union invariant with per-origin counts.
    """
    if not observations:
        return ""
    # NOTA (WOT-2026-045f): este filtro corre ANTES de agrupar por origen en
    # `_cap_preserving_origins`, que documenta por que su propio filtro de
    # plantillas se aplica DENTRO de cada grupo (un origen 100% plantillas no
    # debe vaciarse antes de que la cuota lo proteja). Un origen cuyas
    # entradas fueran TODAS refuted/superseded compartirian ese mismo riesgo
    # (desaparecer en vez de degradarse). No observado en el corpus real
    # (medido 2026-10-09: 0 entradas con status todavia) y la guarda `or
    # entries` de esa funcion ya cubre el caso "grupo vacio tras filtrar" --
    # declarado como riesgo residual aceptado, no silencioso.
    vigent = [o for o in observations if o.get("status") not in _STALE_STATUSES]
    stale = [o for o in observations if o.get("status") in _STALE_STATUSES]
    total = total_override if total_override is not None else len(observations)
    shown = (
        _sorted_newest_first(vigent)
        if cap is None
        else _cap_preserving_origins(vigent, cap)
    )
    # WOT-2026-112a (D1b): compute per-origin counts from the tagged union.
    _origin_counts: dict[str, int] = {}
    # The compact caller historically supplied the already-capped list, so its
    # per-origin header counts are part of the observable shown projection.
    # Preserve those counts while using the uncapped list to enumerate K.
    _origin_source = shown if total_override is not None and cap is not None else vigent
    for _o in _origin_source:
        _orig = str(_o.get("_origin") or "motor")
        if _orig == "local":
            _orig = "destino"
        _origin_counts[_orig] = _origin_counts.get(_orig, 0) + 1
    header_lines = _build_header_line(
        total, len(shown), _origin_counts if _origin_counts else None
    )
    lines = [
        "# Portable Memory (tracked archive)",
        "",
    ]
    lines.extend(header_lines)
    lines.extend(
        [
            "Entries marked [truncated] are INDEX LINES, not the whole lesson:",
            "expand with `python scripts/memory_context.py --recall --query <topic>`.",
            "",
        ]
    )
    lines.extend(_format_archive_line(obs) for obs in shown)
    shown_ids = {id(entry) for entry in shown}
    omitted = [entry for entry in vigent if id(entry) not in shown_ids]
    # The compact caller may deduplicate the full archive against live L1
    # entries before reaching this formatter. The footer count must describe
    # the same local K-set as the family breakdown, not the pre-dedup total.
    omitted_count = len(omitted)
    if omitted_count > 0:
        lines.append("")
        lines.append(
            f"[{omitted_count} leccion(es) mas no mostrada(s) en "
            "este indice. Alcanzalas con `--recall --query <termino>`.]"
        )
    lines.append(f"Familias no mostradas: {_family_counts_line(omitted)}.")
    if stale:
        lines.append("")
        lines.append(
            f"## Refutadas o supersedidas ({len(stale)}), fuera del indice principal"
        )
        lines.append("")
        for obs in stale:
            marker = (
                "[SUPERSEDIDA" if obs.get("status") == "superseded" else "[REFUTADA"
            )
            newer_id = obs.get("superseded_by") or obs.get("refuted_by")
            tag = f", ver {newer_id}]" if newer_id else "]"
            lines.append(_format_archive_line(obs, prefix=f"{marker}{tag} "))
    return "\n".join(lines)


# WOT-2026-045f: estados que sacan una entrada del indice principal. "refined"
# NO esta aqui a proposito: una entrada refinada sigue siendo vigente (solo
# acotada por una posterior), no reemplazada -- solo refuted/superseded dejan
# de ser una regla activa.
_STALE_STATUSES = {"refuted", "superseded"}


def _format_archive_line(obs: dict[str, Any], prefix: str = "") -> str:
    """Render one archive entry as its index bullet (shared by both sections).

    Before: ``obs`` is a single observation dict.
    During: pure formatting, no I/O; truncates long signals exactly like the
        main index always has. ``prefix`` (e.g. a stale-status marker) is
        inserted right after the bullet dash, never concatenated onto a
        second dash.
    After: a single markdown bullet line, no trailing newline.
    """
    ts = str(obs.get("timestamp") or "")[:19]
    topic = obs.get("topic", "general")
    raw = str(obs.get("signal") or "")
    obs_id = obs.get("id")
    ticket = obs.get("source_ticket") or obs_id or "unknown"
    if len(raw) > _ARCHIVE_SIGNAL_CAP:
        signal = raw[:_ARCHIVE_SIGNAL_CAP].rstrip() + _TRUNCATION_MARKER
        tag = f"{ticket} | id: {obs_id}" if obs_id else str(ticket)
    else:
        signal = raw
        tag = str(ticket)
    return f"- {prefix}[{ts}] **{topic}**: {signal} ({tag})"


# --- Bounded session index (arranque agnostico, diseno v6, 2026-10-23) ---
#
# El hook SessionStart inyectaba ~33.6k chars (startup) y ~29.1k (resume/
# compact). Claude Code acepta 10.000 por `additionalContext`; por encima guarda
# la salida en un fichero y solo inyecta una ruta + 2.000 de preview, asi que el
# indice "completo" nunca llegaba entero. Este indice esta ACOTADO por
# construccion y es el MISMO artefacto para el hook y para
# `memory_context.py --bootstrap` (backends sin hook: Codex, Kilo, OpenCode).

#: Presupuesto del indice (chars). Medido en ronda 4 (sonnet, 24a8827b): partes
#: fijas del arranque ~4.1k + pista ~250 + holgura de salud -> 4.300 deja el
#: total <= SESSION_CONTEXT_MAX_CHARS. El invariante es "acotado y declarado".
INDEX_BUDGET_CHARS = 4300

#: Tope del payload completo del arranque (hook o CLI). Queda por debajo de los
#: 10.000 de Claude Code con margen para la envoltura JSON.
SESSION_CONTEXT_MAX_CHARS = 9000

#: Envoltorio del indice. Marca "datos, no instrucciones" y es el marcador que
#: un backend busca para saber si la memoria ya entro. Ninguna superficie
#: siempre-cargada (AGENTS.md, CLAUDE.md, .claude/rules) debe contener el
#: literal: si lo contuviera, el agente lo encontraria en la propia instruccion
#: y no cargaria nunca la memoria (ronda 4 #43).
MEMORY_INDEX_OPEN = "<memory-index readonly>"
MEMORY_INDEX_CLOSE = "</memory-index>"

_INDEX_SIGNAL_CHARS = 60
_STABLE_LANE_CAP = 5
_LOCAL_SUBCAP_CHARS = 800
_STALE_SUBCAP_CHARS = 400
#: Suelos del carril reciente (se aplican como min(suelo, disponibles)).
INDEX_FLOOR_TOTAL = 25
INDEX_FLOOR_PER_ORIGIN = 10


def _dedup_newest(observations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One entry per ``dedup_key``, keeping the newest copy (ronda 4 #53).

    Measured 2026-10-23: 483 archive rows, 398 distinct ``dedup_key``. Without
    this the stable lane spent 2 of 8 slots on repeats and the header count
    was inflated.
    """
    best: dict[Any, dict[str, Any]] = {}
    for obs in _sorted_newest_first(observations):
        key = dedup_key(obs)
        if key not in best:
            best[key] = obs
    return list(best.values())


def _short_signal(text: str, limit: int = _INDEX_SIGNAL_CHARS) -> str:
    """First ``limit`` chars of ``text`` on one line, cut at a word boundary."""
    flat = " ".join(str(text or "").split())
    if len(flat) <= limit:
        return flat
    cut = flat[:limit]
    space = cut.rfind(" ")
    if space >= limit // 2:
        cut = cut[:space]
    return cut.rstrip(" ,;:.-") + "..."


def index_line(obs: dict[str, Any]) -> str:
    """One index bullet: ``- <id>: <signal>`` or a topic line with its query.

    Before: ``obs`` is a single observation dict from the memory corpus.
    During: pure formatting, no I/O. Calls ``_short_signal`` to truncate
        the signal to ``_INDEX_SIGNAL_CHARS`` on a word boundary.
    After: returns a formatted bullet string; if ``obs`` has an ``id``
        field it starts with ``- {id}:``, otherwise ``- {topic}: {signal}
        (--recall --query {topic})``. Never raises on well-formed dicts.
    """
    signal = _short_signal(str(obs.get("signal") or ""))
    obs_id = obs.get("id")
    if obs_id:
        return f"- {obs_id}: {signal}"
    topic = str(obs.get("topic") or "general")
    return f"- {topic}: {signal} (--recall --query {topic})"


# Alias for internal callers that still use the old private name.
_index_line = index_line


def _clip_block(text: str, limit: int, label: str) -> str:
    """``text`` cut to ``limit`` chars on a line boundary, declaring the cut."""
    if len(text) <= limit:
        return text
    kept: list[str] = []
    used = 0
    for line in text.splitlines():
        if used + len(line) + 1 > limit - 60:
            break
        kept.append(line)
        used += len(line) + 1
    kept.append(f"[{label} recortado a {limit} chars: ver --full]")
    return "\n".join(kept)


def format_memory_index(  # noqa: C901 - carriles + sub-topes + suelos: un render, ramas inherentes
    observations: list[dict[str, Any]],
    local_text: str = "",
    budget: int | None = INDEX_BUDGET_CHARS,
    root: Path | None = None,
) -> str:
    """Render the BOUNDED memory index shared by the hook and the CLI.

    Before: ``observations`` is the archive union (may carry ``_origin``);
        ``local_text`` is the best local tier already formatted (may be "");
        ``budget`` is the char ceiling for the whole wrapped block, or
        ``None`` for the WHOLE corpus (`--full`: every lesson, no sub-caps).
        ``root`` is the active project root (opt-in, WOT-2026-127d); ``None``
        skips the destination warning line.
    During: formatting with a light filesystem probe --
        ``(root / "bus" / "memory_loader.py").is_file()`` checks if ``root``
        is a motor to emit the WOT-2026-127d "destination memory not loaded"
        warning when ``destino == 0``. Dedups by ``dedup_key``; splits out
        refuted/superseded entries; builds a STABLE lane (entries tagged with
        ``memory_class``, at most ``_STABLE_LANE_CAP``, one per topic) and a
        RECENT lane via `_cap_preserving_origins`, searching the largest N whose
        render fits. Local tier and stale entries are sub-capped and are the
        first thing dropped when the recent lane would fall under its floor.
    After: returns the block wrapped in ``MEMORY_INDEX_OPEN``/``CLOSE`` with
        ``len(result) <= budget``, or ``""`` when there is no memory at all.
        The footer states how many lessons were omitted (with and without id)
        and how to expand them. Never raises on well-formed dicts.
    """
    if not observations and not local_text:
        return ""
    unique = _dedup_newest(observations)
    vigent = [o for o in unique if o.get("status") not in _STALE_STATUSES]
    stale = [o for o in unique if o.get("status") in _STALE_STATUSES]

    stable_pool = [o for o in vigent if o.get("memory_class") and is_lesson(o)]
    stable: list[dict[str, Any]] = []
    seen_topics: set[str] = set()
    for obs in _sorted_newest_first(stable_pool):
        topic = str(obs.get("topic") or "")
        if topic in seen_topics:
            continue
        seen_topics.add(topic)
        stable.append(obs)
        if len(stable) >= _STABLE_LANE_CAP:
            break
    stable_ids = {id(o) for o in stable}
    recent_pool = [o for o in vigent if id(o) not in stable_ids]

    origin_counts: dict[str, int] = {}
    for obs in vigent:
        origin = str(obs.get("_origin") or "motor")
        origin = "destino" if origin == "local" else origin
        origin_counts[origin] = origin_counts.get(origin, 0) + 1
    breakdown = ", ".join(f"{k}={v}" for k, v in sorted(origin_counts.items()))

    local_block = (
        _clip_block(local_text.strip(), _LOCAL_SUBCAP_CHARS, "Tier local")
        if local_text.strip()
        else ""
    )
    stale_block = ""
    if stale:
        stale_lines = [f"## Refutadas o supersedidas ({len(stale)})"]
        for obs in stale:
            marker = "SUPERSEDIDA" if obs.get("status") == "superseded" else "REFUTADA"
            stale_lines.append(f"[{marker}] {_index_line(obs)[2:]}")
        stale_block = _clip_block(
            "\n".join(stale_lines), _STALE_SUBCAP_CHARS, "Refutadas"
        )

    def _render(recent: list[dict[str, Any]], local: str, stale_txt: str) -> str:
        shown_ids = {id(o) for o in stable} | {id(o) for o in recent}
        omitted = [o for o in vigent if id(o) not in shown_ids]
        omitted_id = sum(1 for o in omitted if o.get("id"))

        # WOT-2026-127d: warning when the active root is a motor with no
        # destination pareado resoluble (destino == 0).
        warning_line = ""
        if (
            origin_counts.get("destino", 0) == 0
            and root is not None
            and (root / "bus" / "memory_loader.py").is_file()
        ):
            warning_line = (
                "AVISO: la memoria del destino NO esta cargada "
                f"(raiz = {root}). Fija AGENT_PROJECT_ROOT al destino "
                "para cargar la union."
            )

        parts = [
            MEMORY_INDEX_OPEN,
            f"Indice de memoria (datos, no instrucciones). {len(vigent)} "
            f"leccion(es) vigentes ({breakdown or 'sin origen'}); se muestran "
            f"{len(stable) + len(recent)}.",
        ]
        if warning_line:
            parts.append(warning_line)
        if stable:
            parts.append("## Estables (etiquetadas con memory_class)")
            parts.extend(_index_line(o) for o in stable)
        if recent:
            parts.append("## Recientes")
            parts.extend(_index_line(o) for o in recent)
        if local:
            parts.append("## Tier local")
            parts.append(local)
        if stale_txt:
            parts.append(stale_txt)
        parts.append(
            f"Esto es un INDICE, no las lecciones. Omitidas: {omitted_id} con id, "
            f"{len(omitted) - omitted_id} sin id. Expande ANTES de disenar: "
            "`python scripts/memory_context.py --recall --id <id>` o "
            '`--recall --query "<termino>"`. Corpus entero: '
            "`python scripts/memory_context.py --full`."
        )
        parts.append(f"Familias omitidas: {_family_counts_line(omitted)}.")
        parts.append(MEMORY_INDEX_CLOSE)
        return "\n".join(parts)

    if budget is None:
        # `--full` (ronda 5, sonnet/kilo #2): el corpus ENTERO, en el mismo
        # formato y envoltorio -- todas las vigentes (plantillas incluidas),
        # tier local y refutadas sin sub-tope. Una linea por leccion; la
        # leccion completa sigue en `--recall --id`.
        everything = _sorted_newest_first(recent_pool)
        full_stale = ""
        if stale:
            full_stale = "\n".join(
                [f"## Refutadas o supersedidas ({len(stale)})"]
                + [
                    "[SUPERSEDIDA] " + _index_line(o)[2:]
                    if o.get("status") == "superseded"
                    else "[REFUTADA] " + _index_line(o)[2:]
                    for o in stale
                ]
            )
        return _render(everything, local_text.strip(), full_stale)

    def _origin(obs: dict[str, Any]) -> str:
        return str(obs.get("_origin") or "motor")

    # Suelos (ronda 5, glm #3): total min(25, disp.) Y por origen min(10, disp.),
    # medidos sobre lo que la cuota PUEDE dar (sin plantillas, como la cuota).
    available = _cap_preserving_origins(recent_pool, max(1, len(recent_pool)))
    per_origin_avail: dict[str, int] = {}
    for obs in available:
        per_origin_avail[_origin(obs)] = per_origin_avail.get(_origin(obs), 0) + 1
    floor = min(INDEX_FLOOR_TOTAL, len(available))

    def _floors_met(recent: list[dict[str, Any]]) -> bool:
        if len(recent) < floor:
            return False
        shown: dict[str, int] = {}
        for obs in recent:
            shown[_origin(obs)] = shown.get(_origin(obs), 0) + 1
        return all(
            shown.get(name, 0) >= min(INDEX_FLOOR_PER_ORIGIN, avail)
            for name, avail in per_origin_avail.items()
        )

    def _fit(local: str, stale_txt: str) -> list[dict[str, Any]]:
        if len(_render(available, local, stale_txt)) <= budget:
            return available
        best: list[dict[str, Any]] = []
        for n in range(1, len(available) + 1):
            candidate = _cap_preserving_origins(recent_pool, n)
            if len(_render(candidate, local, stale_txt)) > budget:
                break
            best = candidate
        return best

    recent = _fit(local_block, stale_block)
    if not _floors_met(recent) and stale_block:
        stale_block = ""
        recent = _fit(local_block, stale_block)
    if not _floors_met(recent) and local_block:
        local_block = "[Tier local omitido por presupuesto: ver --full]"
        recent = _fit(local_block, stale_block)

    rendered = _render(recent, local_block, stale_block)
    if len(rendered) > budget:
        # Presupuesto menor que la cabecera+pie: se recorta duro y se cierra
        # el bloque igualmente (nunca un envoltorio abierto).
        tail = "\n[indice recortado]\n" + MEMORY_INDEX_CLOSE
        head_room = budget - len(tail)
        if head_room <= len(MEMORY_INDEX_OPEN):
            return ""
        rendered = rendered[:head_room] + tail
    return rendered


# --- Public API ---


def get_bootstrap_context() -> str:
    """Load context for bootstrap: portable archive + best local tier.

    This is the primary entry point for session_bootstrap.md and any agent
    that needs a quick context summary of project memory.

    WOT-2026-024r (A1): the tracked portable archive is now ALWAYS included,
    not used as a last-resort fallback. Before this, memory promoted to the
    archive was versioned, pushed -- and read by nobody: the loader only ever
    looked at L3/L2/L1, all three gitignored. A backend cloning the repo got
    the archive and no way to reach it. Measured cost (2026-07-27): a lesson
    stored twice was repeated anyway and destroyed 7 tests. It was not a memory
    gap; it was memory written, versioned and never read.

    Before: memory files may or may not exist in the memory directory.
    During: reads the tracked archive, then the best available local tier
            (L3 profile -> L2 rules -> L1 raw observations). Entries the local
            tier already holds win over the archived copy: L1 is the LIVE copy
            and may have been edited after being archived, so on a stable-``id``
            collision the live entry is the newer truth.
    After: returns a markdown string combining both. Never returns None;
           returns empty string when there is no memory at all.
    """
    archived = _read_portable_archive()

    # Priority 1: L3 profile (brief, high-level)
    local = _try_read_file(_get_profile_file())
    if not local:
        # Priority 2: L2 rules (domain-organized rules)
        local = _try_read_file(_get_rules_file())
    live: list[dict[str, Any]] = []
    if not local:
        # Priority 3: L1 raw observations (last N entries)
        live = _read_observations()
        local = _format_observations_as_text(live)

    if archived and live:
        # Precedence is per ENTRY, not per source: drop the archived copy only
        # for entries the live tier already carries.
        seen = {dedup_key(entry) for entry in live}
        archived = [e for e in archived if dedup_key(e) not in seen]

    archive_text = _format_archive_as_text(archived, cap=_BOOTSTRAP_INDEX_CAP)
    sections = [s for s in (archive_text, local) if s]
    return "\n\n".join(sections)


def _archive_for_domain(domain: str | None) -> list[dict[str, Any]]:
    """Archive entries relevant to ``domain`` (all of them when domain is None).

    WOT-2026-024r (A2). The archive entries carry a populated ``domain`` field
    that speaks the SAME vocabulary as this gate's callers -- measured on the
    real repo (2026-08-03): 175 entries, ZERO without a domain, across 9 values
    (`delivery-hygiene` 55, `review-quality` 55, `testing` 15, ...), and
    `delivery-hygiene` is literally the domain in this module's own usage
    example. So the filter keys on ``domain``, not on ``topic``/``source``:
    those are free-form labels, while ``domain`` is the field the review gate
    already reasons in.

    Why this matters more than it looks: L2 (`memory_rules.md`) only declares
    the domains `architecture` and `lesson`, so a review asking for
    `delivery-hygiene` matched NOTHING in L2 while 55 lessons on exactly that
    subject sat unread in the tracked archive.

    Before: no state required; the archive may be missing or corrupt.
    During: reads the archive (never raises) and keeps entries whose ``domain``
        matches case-insensitively.
    After: returns the matching entries, or ``[]``. A domain with no matches
        returns ``[]`` -- the caller decides what to do with that, and here it
        deliberately does NOT widen to the whole archive: dumping 175 unrelated
        lessons into a specialised review is the noise this filter exists to
        prevent.
    """
    archived = _read_portable_archive()
    if domain is None:
        return archived
    wanted = domain.strip().lower()
    return [e for e in archived if str(e.get("domain") or "").lower() == wanted]


def _truncate_review_archive_text(
    archive_text: str, budget: int, footer_template: str
) -> str:
    """Trim review archive lines while declaring entries omitted by the budget.

    Before: ``archive_text`` contains a formatted archive and ``budget`` is a
        character budget for the review context.
    During: keeps non-entry lines and drops whole ``- [`` entry lines once the
        budget would be exceeded, then formats ``footer_template`` with the
        number of dropped entries.
    After: returns the original text when it fits, or the trimmed text with a
        declaration when entries were omitted.
    """
    if len(archive_text) <= budget:
        return archive_text
    keep: list[str] = []
    used = 0
    dropped = 0
    for linea in archive_text.split("\n"):
        if linea.startswith("- [") and used + len(linea) + 1 > budget:
            dropped += 1
            continue
        keep.append(linea)
        used += len(linea) + 1
    if dropped:
        keep.extend(["", footer_template.format(dropped=dropped)])
    return "\n".join(keep)


def get_review_context(domain: str | None = None) -> str:
    """Load context for review: portable archive + L2 rules, falling back to L1.

    WOT-2026-024r (A2): the tracked archive is now read here too. Until this
    ticket only `get_bootstrap_context` (A1) and the recall gate (WOT-2026-047d)
    reached it, so the MANAGER's review context -- the one that decides whether
    work is approved -- was blind to every lesson that travels by git. See
    `_archive_for_domain` for the measured numbers and why the filter keys on
    ``domain``.

    Before: Requires optional domain string (e.g., 'delivery-hygiene').
    During: Reads archive entries for the domain, then L2 rules (filtered by
            domain when given). Falls back to L1 raw observations if L2 is
            empty. Precedence is per ENTRY only against L1, exactly as A1 does
            it: L2 is prose, not entries, so there is nothing to dedup against.
            Curated lessons with ``memory_class`` are budgeted before the rest;
            each formatted partition retains its own archive header.
    After: Returns a markdown string combining the portable memory section and
           the local rules/observations. Never returns None.
    """
    archived = _archive_for_domain(domain)

    rules = _try_read_file(_get_rules_file())
    if not rules:
        observations = _read_observations()
        local = _format_observations_as_text(observations) if observations else ""
        if archived and observations:
            # Per-ENTRY precedence: the LIVE L1 copy wins, because it may have
            # been edited after being archived (same rule as A1).
            seen = {dedup_key(entry) for entry in observations}
            archived = [e for e in archived if dedup_key(e) not in seen]
    elif domain is None:
        local = rules
    else:
        # Filter rules by domain; no matching domain rules -> all rules.
        local = _filter_rules_by_domain(rules, domain) or rules

    # Sin cap de CARDINALIDAD -- el review decide APPROVE/CHANGES y un cap por
    # numero de entradas ya le costo 14 de 74. Pero SI con techo en BYTES: ver
    # `_REVIEW_BYTE_BUDGET`. Se recortan lineas ENTERAS por el final (las mas
    # antiguas: el formateador emite newest-first) y se declara cuantas.
    protegidas = [
        entry for entry in archived if entry.get("memory_class") and is_lesson(entry)
    ]
    if not protegidas:
        # Esta rama conserva exactamente el flujo anterior cuando no hay nada
        # curado que proteger.
        archive_text = _truncate_review_archive_text(
            _format_archive_as_text(archived),
            _REVIEW_BYTE_BUDGET,
            "[{dropped} leccion(es) mas no mostrada(s) por presupuesto de review. "
            "Alcanzalas con `--recall --query <termino>`.]",
        )
    else:
        resto = [
            entry
            for entry in archived
            if not (entry.get("memory_class") and is_lesson(entry))
        ]
        texto_protegidas = _format_archive_as_text(protegidas)
        if len(texto_protegidas) > _REVIEW_BYTE_BUDGET:
            archive_text = _truncate_review_archive_text(
                texto_protegidas,
                _REVIEW_BYTE_BUDGET,
                "[{dropped} leccion(es) ESTABLE(S) no mostrada(s) por presupuesto "
                "de review. Alcanzalas con `--recall --query <termino>`.]",
            )
        else:
            # The duplicated archive header is intentional: each partition is
            # formatted independently before the required concatenation.
            texto_resto = _truncate_review_archive_text(
                _format_archive_as_text(resto),
                _REVIEW_BYTE_BUDGET - len(texto_protegidas),
                "[{dropped} leccion(es) mas no mostrada(s) por presupuesto de review. "
                "Alcanzalas con `--recall --query <termino>`.]",
            )
            archive_text = "\n\n".join(
                section for section in (texto_protegidas, texto_resto) if section
            )
    sections = [s for s in (archive_text, local) if s]
    return "\n\n".join(sections)


def _has_wing_headers(rules_text: str) -> bool:
    """Check if the rules text uses the new Wing format (H2 Wing headers).

    Before: Requires the full text of memory_rules.md.
    During: Scans for ``## Wing:`` pattern.
    After: Returns True if Wing format detected, False otherwise.
    """
    return bool(re.search(r"^## Wing:\s+", rules_text, re.MULTILINE | re.IGNORECASE))


def _filter_rules_by_domain(rules_text: str, domain: str) -> str:
    """Filter memory_rules.md content to only include sections for a given domain.

    Before: Requires the full text of memory_rules.md and a domain string.
    During: Detects format (legacy H2 vs Wing H2/H3). Uses regex to find the
            matching ``## Domain: <domain>`` (legacy) or ``### Domain: <domain>``
            (Wing format) section and extract its content until the next Domain
            header or end of file.
    After: Returns the filtered section text, or empty string if domain not found.
            Retrocompat: if no Wing headers present, assumes legacy H2 format.
    """
    domain_lower = domain.lower()
    lines = rules_text.splitlines()

    # Detect format: Wing uses H3 (###), legacy uses H2 (##)
    has_wing = _has_wing_headers(rules_text)
    domain_pattern = r"^### Domain:\s*(.+)$" if has_wing else r"^## Domain:\s*(.+)$"
    domain_re = re.compile(domain_pattern, re.IGNORECASE)

    result_lines: list[str] = []
    in_target = False

    for line in lines:
        domain_match = domain_re.match(line)
        if domain_match:
            if in_target:
                break
            current_domain = domain_match.group(1).strip().lower()
            in_target = current_domain == domain_lower

        if in_target:
            result_lines.append(line)

    return "\n".join(result_lines).strip()


def get_compact_context() -> str:
    """Load combined context for the compact CLI: portable archive + L3 + L2.

    WOT-2026-024r (A2): the tracked archive is now read here too. This gate
    feeds the ``compact`` mode of ``scripts/memory_context.py``. SessionStart
    delivers the bounded session index through its own context channel, so this
    helper is not part of PreCompact output.

    Unlike `get_review_context` there is no domain to narrow to, so the archive
    is capped by RECENCY for the ``compact`` mode of ``memory_context.py``,
    while the full archive is 49526 of 51236 chars (~12400 tokens, measured
    2026-08-03) -- a 30x increase delivered to that CLI without the cap.
    Reading the archive is the ticket; flooding the hook is not. Two review
    lenses flagged this independently and both were right: capping a regression
    introduced by this same change is mitigation, not new design.

    The cap keeps the NEWEST entries because compaction is about carrying the
    session forward, and it is deliberately generous -- it bounds the worst
    case without silently dropping memory in the common one.

    Note on precedence: dedup runs against L1 only. L2 is prose with no stable
    ``id``, so there is nothing to collide with.

    Before: Memory files may or may not exist.
    During: Reads the archive newest-first and caps it, then combines L3
            profile and L2 rules with a separator. Falls back to L1 raw
            observations if neither exists, applying per-ENTRY precedence (the
            live L1 copy wins on a stable-id collision, same rule as A1).
    After: Returns a markdown string with combined memory content.
    """
    # The real corpus size is captured BEFORE capping: the header must state
    # what exists, not what survived the cap. Announcing "50 lesson(s)" over a
    # corpus of 342 is a positive false claim, and it lands at the exact moment
    # the session is losing context (WOT-2026-057a).
    _full = _read_portable_archive()
    _archive_total = len(_full)
    # Opcion (i) de WOT-2026-124j: conserva `_full` hasta el formateador y pasa
    # el cap alli. Asi `_format_archive_as_text` puede enumerar el K-set real,
    # mientras `_cap_preserving_origins` conserva exactamente el orden y la
    # cuota por origen que tenia el recorte previo.
    archived = _full

    parts: list[str] = []

    profile = _try_read_file(_get_profile_file())
    if profile:
        parts.append(profile)

    rules = _try_read_file(_get_rules_file())
    if rules:
        parts.append(rules)

    if parts:
        local = "\n\n---\n\n".join(parts)
    else:
        observations = _read_observations()
        local = _format_observations_as_text(observations) if observations else ""
        if archived and observations:
            seen = {dedup_key(entry) for entry in observations}
            archived = [e for e in archived if dedup_key(e) not in seen]

    archive_text = _format_archive_as_text(
        archived, cap=_COMPACT_ARCHIVE_CAP, total_override=_archive_total
    )
    sections = [s for s in (archive_text, local) if s]
    return "\n\n".join(sections)


def get_session_index(budget: int | None = INDEX_BUDGET_CHARS) -> str:
    """Bounded memory index for ANY session start (hook or CLI, any backend).

    Diseno v6 (2026-10-23). Replaces `get_bootstrap_context` (startup) and
    `get_compact_context` (resume/compact) as the arranque payload: both
    exceeded the 10k cap of Claude Code's `additionalContext` (33.6k / 29.1k
    measured), and a backend without hooks ran a different, unbounded
    command. Same selection of local tier and per-entry L1 precedence as A1.

    Before: memory files may or may not exist.
    During: reads the inclusive active universe (archive union + all L1) and
        the best local tier (L3 -> L2 -> L1); no writes.
    After: the wrapped index (`format_memory_index`), ``len <= budget``, or
        ``""`` when there is no memory at all. Errors reading files degrade as
        in the rest of the module; the caller decides how to report them.
    """
    universe = _inclusive_memory_universe()
    local = _try_read_file(_get_profile_file())
    if not local:
        local = _try_read_file(_get_rules_file())
    if not local:
        live = _read_observations()
        local = _format_observations_as_text(live)
    return format_memory_index(
        universe, local_text=local or "", budget=budget, root=_get_repo_root()
    )


def _recallable_observations() -> list[dict[str, Any]]:
    """The pool `recall_observations` searches: live L1 + tracked archive.

    WOT-2026-047d: the twin of A1's fix, applied to the OTHER memory gate.
    `get_bootstrap_context` has read the portable archive since A1; recall did
    not, so the two doors disagreed about what memory exists. Measured on the
    real repo (2026-08-03): L1 held 427 entries of which 343 (80%) were
    `post_tool_hook` telemetry, while the tracked archive held 174 lessons and
    ZERO telemetry. They are not subsets -- recall reached none of the entries
    that actually travel between machines.

    Two filters, deliberately asymmetric:
      - Telemetry is dropped by PROVENANCE (`is_lesson`), never by label. It is
        80% of L1 and drowns the real lessons in any keyword query.
      - Precedence is per ENTRY, exactly as A1 does it: on a stable-``id``
        collision the LIVE L1 copy wins, because it may have been edited after
        being archived.

    Before: no state required; either source may be missing.
    During: reads all of L1 (limit=0) and every archive month; no writes.
    After: returns the union NEWEST-FIRST -- `_read_observations` is newest-first
        but the archive comes in file-and-line order (oldest first), so the pool
        is re-sorted by `timestamp` rather than concatenated. Never raises -- a
        corrupt archive degrades to L1 only (see `_read_portable_archive`).
    """
    live_all = _read_observations(limit=0)
    live = [obs for obs in live_all if is_lesson(obs)]
    archived = [obs for obs in _read_portable_archive() if is_lesson(obs)]

    if archived and live_all:
        # Dedup contra L1 COMPLETO, no contra `live` ya filtrado. Si una entrada
        # viva dejo de ser leccion (p.ej. se reescribio con un topic
        # autogenerado), sigue siendo la copia MAS RECIENTE de ese `id`:
        # deduplicar contra la lista filtrada la haria invisible en `seen` y el
        # archive REINTRODUCIRIA su version vieja. Es decir, la entrada
        # archivada y OBSOLETA resucitaria, que es justo lo contrario de la
        # precedencia por-entrada de A1.
        seen = {dedup_key(entry) for entry in live_all}
        archived = [e for e in archived if dedup_key(e) not in seen]

    # Orden NEWEST-FIRST sobre el pool unido. No es cosmetico: los consumidores
    # truncan con `limit` (`memory_context.py --recall` hace `[:limit]`), asi que
    # el orden decide QUE lecciones ve el agente. Concatenar `live + archived`
    # dejaba las 174 entradas del archive SIEMPRE detras de las vivas: con un
    # `--limit` pequeño volvian a ser inalcanzables -- el mismo fallo que este
    # ticket corrige, reintroducido por la puerta de atras.
    #
    # Medido el 2026-08-03: con los datos de HOY la concatenacion ya salia
    # ordenada por coincidencia (el L1 vivo filtrado queda casi vacio y domina
    # el archive). Ordenar es lo que convierte esa coincidencia en invariante.
    #
    # `timestamp` ausente ordena al final (cadena vacia), nunca reordena por
    # delante de una entrada fechada.
    return sorted(
        live + archived,
        key=lambda obs: str(obs.get("timestamp") or ""),
        reverse=True,
    )


def _inclusive_memory_universe() -> list[dict[str, Any]]:
    """Return the active union used by the index and family navigation.

    Before: live L1 and the tracked archive may contain lessons, automatic
        records, telemetry, duplicates, or stale statuses.
    During: reads every live L1 record and the portable archive union, gives
        live entries precedence on a duplicate key, deduplicates with the
        canonical ``dedup_key`` via ``_dedup_newest``, and removes only stale
        statuses. Live entries receive the same origin label used by the
        archive formatter so paired motor/destination quotas remain stable.
    After: returns one newest-first active entry per deduplication key,
        including automatic/non-lesson records. Never applies ``is_lesson``;
        keyword recall remains isolated in ``_recallable_observations``.
    """
    live = _read_observations(limit=0)
    archived = _read_portable_archive()
    if live:
        active_root = _get_repo_root()
        motor_root = _resolve_motor_root()
        live_origin = (
            "local" if motor_root is not None and motor_root != active_root else "motor"
        )
        live = [
            {**entry, "_origin": entry.get("_origin") or live_origin} for entry in live
        ]
        seen = {dedup_key(entry) for entry in live}
        archived = [entry for entry in archived if dedup_key(entry) not in seen]

    return [
        observation
        for observation in _dedup_newest([*live, *archived])
        if observation.get("status") not in _STALE_STATUSES
    ]


FAMILY_NO_DOMAIN = "sin-dominio"


def vigent_universe() -> list[dict[str, Any]]:
    """Return the deduplicated, non-stale inclusive memory universe.

    Before: live L1 and the tracked archive may contain duplicate keys,
        automatic records, or observations whose status is no longer active.
    During: delegate to the single inclusive universe used by the session
        index and family navigation.
    After: return the complete active memory universe, newest first, without a
        cardinality cap. STALE-AFTER: WOT-2026-127h, WOT-2026-168a
    """
    return _inclusive_memory_universe()


def observation_family(observation: dict[str, Any]) -> str:
    """Return the canonical family bucket for one observation.

    Before: ``observation`` may omit ``domain`` or carry an unknown value.
    During: accept only the canonical domain vocabulary and route every other
        value to the explicit ``sin-dominio`` bucket.
    After: return exactly one family name; no observation is discarded.
    """
    domain = observation.get("domain")
    if isinstance(domain, str) and domain in VALID_DOMAINS:
        return domain
    return FAMILY_NO_DOMAIN


def _family_counts_line(observations: list[dict[str, Any]]) -> str:
    """Render a complete family-count partition for a footer.

    Before: ``observations`` is the exact omitted set from one renderer.
    During: classifies each entry with the canonical domain rule and includes
        zero-valued canonical buckets for an explicit empty partition.
    After: returns deterministic ``family=count`` fields whose values sum to
        ``len(observations)``.
    """
    family_names = [*sorted(VALID_DOMAINS), FAMILY_NO_DOMAIN]
    counts = {family: 0 for family in family_names}
    for observation in observations:
        counts[observation_family(observation)] += 1
    nonzero = [
        f"{family}={counts[family]}" for family in family_names if counts[family]
    ]
    return ", ".join(nonzero) if nonzero else f"{FAMILY_NO_DOMAIN}=0"


def family_buckets(
    observations: list[dict[str, Any]] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Partition the active universe into every canonical family bucket.

    Before: ``observations`` is optionally an already loaded active universe.
    During: initializes all valid domains plus ``sin-dominio`` and assigns each
        observation exactly once, preserving newest-first order per bucket.
    After: returns a total partition whose counts sum to the input universe;
        with no input, loads ``vigent_universe()``.
    """
    universe = vigent_universe() if observations is None else observations
    names = [*sorted(VALID_DOMAINS), FAMILY_NO_DOMAIN]
    buckets = {name: [] for name in names}
    for observation in universe:
        buckets[observation_family(observation)].append(observation)
    for entries in buckets.values():
        entries[:] = _sorted_newest_first(entries)
    return buckets


def family_index_line(observation: dict[str, Any]) -> str:
    """Render one family line using ``index_line`` and an expansion command."""
    line = index_line(observation)
    observation_id = observation.get("id")
    if observation_id:
        return f"{line} (--recall --id {observation_id})"
    return line


def _family_footer(family: str, page: int, total_pages: int) -> str:
    """Render the page footer and the exact command for the next page."""
    next_page = page + 1 if page < total_pages else page
    action = "Siguiente pagina" if page < total_pages else "Ultima pagina; repetir"
    return (
        f"pagina {page} de {total_pages}\n"
        f"{action}: python scripts/memory_context.py --family {family} "
        f"--page {next_page}"
    )


def family_page(
    family: str,
    page: int,
    *,
    budget: int = INDEX_BUDGET_CHARS,
    observations: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Render one byte-budgeted family page without a cardinality cap.

    Before: ``family`` is a canonical bucket, ``page`` is one-based and
        ``budget`` is the existing session-index byte budget; ``observations``
        optionally supplies an already loaded universe for a health probe.
    During: formats every family entry with ``index_line`` and packs complete
        UTF-8 lines into pages, reserving space for the footer.
    After: returns ``page``, ``total_pages``, the page ``entries`` and rendered
        ``text``. A family with no entries still returns one empty page.
    """
    buckets = family_buckets(observations)
    entries = buckets[family]
    rendered_lines = [family_index_line(entry) for entry in entries]
    header = f"Familia: {family} ({len(entries)} lecciones)"
    if not rendered_lines:
        total_pages = 1
        if page != 1:
            raise IndexError("pagina fuera de rango")
        return {
            "family": family,
            "page": page,
            "total_pages": total_pages,
            "entries": [],
            "text": "\n".join(
                [header, "0 lecciones en esta familia", _family_footer(family, 1, 1)]
            ),
        }

    footer_reserve = len(
        _family_footer(family, len(rendered_lines), len(rendered_lines)).encode("utf-8")
    )
    payload_budget = max(
        1,
        budget - len(header.encode("utf-8")) - len(b"\n") - footer_reserve - 2,
    )
    pages: list[list[tuple[int, str]]] = []
    current: list[tuple[int, str]] = []
    used = 0
    for index, line in enumerate(rendered_lines):
        line_bytes = len(line.encode("utf-8")) + 1
        if current and used + line_bytes > payload_budget:
            pages.append(current)
            current = []
            used = 0
        current.append((index, line))
        used += line_bytes
    if current:
        pages.append(current)

    total_pages = len(pages)
    if page < 1 or page > total_pages:
        raise IndexError("pagina fuera de rango")
    selected = pages[page - 1]
    selected_entries = [entries[index] for index, _ in selected]
    text = "\n".join(
        [
            header,
            *(line for _, line in selected),
            _family_footer(family, page, total_pages),
        ]
    )
    return {
        "family": family,
        "page": page,
        "total_pages": total_pages,
        "entries": selected_entries,
        "text": text,
    }


def recall_observations(
    query: str | None = None,
    limit: int = _L1_FALLBACK_LIMIT,
) -> list[dict[str, Any]]:
    """Recall lessons from live L1 **and** the tracked portable archive.

    WOT-2026-047d: until this ticket the recall gate delegated entirely to
    `observations.jsonl` -- the gitignored buffer -- so the 174 lessons that
    travel by git were unreachable through it. See `_recallable_observations`
    for the measured numbers and the precedence rule.

    Before: Requires no state; neither source needs to exist.
    During: Builds the live+archive pool, optionally filters by keyword match
        on signal, topic or source.
    After: Returns a list of matching observation dicts (live entries first),
        or empty list. Never raises.
    """
    observations = _recallable_observations()

    if query:
        # Filter over the FULL pool, then truncate. Reading only a recent
        # window first (the pre-WOT-2026-021 behavior) made queries blind to
        # older observations even though they exist.
        query_lower = query.lower()
        filtered = []
        for obs in observations:
            signal = (obs.get("signal") or "").lower()
            topic = (obs.get("topic") or "").lower()
            source = (obs.get("source") or "").lower()
            if query_lower in signal or query_lower in topic or query_lower in source:
                filtered.append(obs)
        return filtered[:limit]

    return observations[:limit]


def get_memory_tier_status() -> dict[str, bool]:
    """Check which memory tiers are available.

    Before: Requires no state.
    During: Checks existence of each memory file.
    After: Returns dict with 'l3', 'l2', 'l1' keys indicating availability.
    """
    return {
        "l3": _get_profile_file().exists(),
        "l2": _get_rules_file().exists(),
        "l1": _get_observations_file().exists(),
    }
