#!/usr/bin/env python3
"""GSR-subset check for autonomous batch_run reports (WOT-2026-025k).

Contract (WOT-2026-025k): in a `batch_run_<ts>.json` written by the
autonomous ticket batch, `tickets{}` is the CANONICAL index of terminal
states. `group_stop_reports` (GSR) must never reference a ticket ABSENT from
`tickets{}`.

Origin (F1, 2026-07-16): PREDICATE #3 (`contabilidad_completa`) self-declared
PASS while `tickets{}` was incomplete. An auditor re-deriving the universe
SOLELY from `tickets{}` loses any ticket that reached a terminal state only
via a GSR entry -- a silent false green. This check makes that gap explicit
and fails closed.

Second contract (WOT-2026-058t, measured 2026-08-23 on
`FP-20260823-BUS-Y-RECIBO`): the PREDICATE conditions 1/2 (`schema_valido`,
`dag_aciclico`) declared `exit_code: 0` for `validate_batch_dag.py` with the
note "validated pre-execution by the flight plan" while NO DAG-JSON existed
for that flight anywhere in `flight_plans/`. That citation names no
verifiable artifact:
`exit_code: 0` over a command that could never have run is the same false
green family. This script now rejects a batch_run that (i) names a flight in
the `FP-` convention AND (ii) claims conditions 1/2 succeeded (`exit_code:
0`) AND (iii) has no DAG-JSON with a matching stem under `flight_plans/`.
A flight that declares the DAG absent (conditions emitted `N/A`, per the
DoD sin-DAG remedy) does NOT claim 0 and therefore passes: declared absence
is not a verified claim. Historical batch_runs whose `flight` field predates
the `FP-` convention (descriptive text, G-xxxx ids) and reports with no
`flight` field at all are intentionally left unconstrained: the convention
only binds names that opt into it.

Origin scope is deliberately minimal for the GSR part: `tickets` may be a
dict keyed by ticket-id, a list of `{id, ...}` objects, or absent (empty
universe); the check tolerates all three shapes.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any


CANONICAL_PREDICATE_CONDITIONS: tuple[str, ...] = (
    "schema_valido",
    "dag_aciclico",
    "contabilidad_completa",
    "cierres_auditables",
    "suite_final_verde",
    "auditor_emitido",
    "repos_codigo_limpios",
    "estado_operativo_destino_atribuible",
    "estado_operativo_valido",
)
DUAL_CONTRACT_CONDITION = "auditor_emitido"
EVIDENCE_BEARING_CONDITIONS: tuple[str, ...] = tuple(
    condition
    for condition in CANONICAL_PREDICATE_CONDITIONS
    if condition != DUAL_CONTRACT_CONDITION
)
_V9_OPT_IN_MARKERS = frozenset(
    {"repos_codigo_limpios", "estado_operativo_destino_atribuible"}
)
_NUMBER_PREFIX_RE = re.compile(r"^\d+_")
_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
_OBSERVED_VALUE_KEYS = (
    "exit_code",
    "exit",
    "value",
    "metric",
    "result",
    "total_errors",
    "audited_after",
    "tested_commit_sha",
)


def _normalize_condition_key(key: str) -> str:
    """Before: recibe una clave de condición del bloque `PREDICATE`.
    During: elimina cualquier prefijo numérico seguido de `_`. After: devuelve
    la clave canónica sin prefijo, manteniendo intacto el resto del texto.
    """
    return _NUMBER_PREFIX_RE.sub("", key)


def _predicate_map(payload: dict[str, Any]) -> dict[str, Any]:
    """Before: recibe el payload JSON ya parseado. During: comprueba que
    `PREDICATE` sea un diccionario y normaliza sus claves. After: devuelve el
    mapa normalizado o `{}` si el bloque no tiene forma de diccionario.
    """
    predicate = payload.get("PREDICATE")
    if not isinstance(predicate, dict):
        return {}
    return {_normalize_condition_key(key): value for key, value in predicate.items()}


def _predicate_is_strict(payload: dict[str, Any]) -> bool:
    """Before: recibe un payload potencialmente histórico o v9. During:
    comprueba que `PREDICATE` sea dict, que opte por un marcador v9 y que
    contenga al menos una entrada estructurada. After: devuelve True solo para
    informes estrictos/actuales; históricos, ausentes o prosa devuelven False.
    """
    predicate = payload.get("PREDICATE")
    if not isinstance(predicate, dict):
        return False
    normalized = _predicate_map(payload)
    return bool(
        set(normalized).intersection(_V9_OPT_IN_MARKERS)
        and any(isinstance(value, dict) for value in predicate.values())
    )


def _has_observed_value(entry: Any) -> bool:
    """Before: recibe una entrada de condición posiblemente malformada.
    During: busca una clave observada con un escalar válido. After: devuelve
    True solo si la entrada es dict y aporta una observación no declarativa.
    """
    return isinstance(entry, dict) and any(
        key in entry and _is_observed_scalar(key, entry[key])
        for key in _OBSERVED_VALUE_KEYS
    )


def _is_observed_scalar(key: str, value: Any) -> bool:
    """Before: recibe la clave y el valor de una posible observación. During:
    valida booleanos, commits SHA, números y strings numéricos según la clave.
    After: devuelve True solo cuando el par clave/valor acredita una
    observación real.
    """
    if isinstance(value, bool):
        return False
    if key == "tested_commit_sha":
        return isinstance(value, str) and bool(_SHA_RE.match(value.strip()))
    if isinstance(value, (int, float)):
        return True
    if isinstance(value, str):
        try:
            float(value.strip())
            return True
        except (TypeError, ValueError):
            return False
    return False


def _nonempty_str(value: Any) -> bool:
    """Before: recibe cualquier valor de un campo textual. During: comprueba
    tipo string y contenido no vacío tras `strip()`. After: devuelve el
    resultado booleano de esa validación.
    """
    return isinstance(value, str) and bool(value.strip())


def _condition_evidence_findings(
    condition: str, predicate: dict[str, Any]
) -> list[str]:
    """Before: recibe una condición canónica y el mapa PREDICATE normalizado.
    During: valida presencia, estructura, comando y valor observado, con la
    excepción N/A documentada para schema y DAG. After: devuelve los findings
    de evidencia de esa condición en orden estable.
    """
    if condition not in predicate:
        return [f"[PREDICATE] condicion '{condition}' ausente del bloque PREDICATE"]

    entry = predicate[condition]
    if (
        condition in {"schema_valido", "dag_aciclico"}
        and isinstance(entry, dict)
        and isinstance(entry.get("cumple"), str)
        and entry["cumple"].lower() in {"n/a", "n-a", "na"}
    ):
        if _nonempty_str(entry.get("motivo")):
            return []
        return [
            f"[PREDICATE] condicion '{condition}' con cumple N/A sin 'motivo' no vacio"
        ]

    if not isinstance(entry, dict):
        return [f"[PREDICATE] condicion '{condition}' no es un objeto estructurado"]

    findings: list[str] = []
    if not _nonempty_str(entry.get("command")):
        findings.append(f"[PREDICATE] condicion '{condition}' sin 'command' no vacio")
    if not _has_observed_value(entry):
        findings.append(
            f"[PREDICATE] condicion '{condition}' sin valor observado "
            "(exit_code/metrica)"
        )
    return findings


def _dual_condition_findings(predicate: dict[str, Any]) -> list[str]:
    """Before: recibe el mapa PREDICATE normalizado de un informe estricto.
    During: aplica el contrato dual de `auditor_emitido`, rechazando solo una
    autocertificación PASS/true. After: devuelve cero o un finding dual.
    """
    if DUAL_CONTRACT_CONDITION not in predicate:
        return ["[PREDICATE] condicion 6 'auditor_emitido' ausente"]

    condition6 = predicate[DUAL_CONTRACT_CONDITION]
    if isinstance(condition6, dict):
        marker = next(
            (
                condition6[key]
                for key in ("cumple", "verdict", "status")
                if key in condition6
            ),
            None,
        )
    else:
        marker = condition6
    accepted_pass_markers = {
        "true",
        "pass",
        "passed",
        "cumple",
        "ok",
        "approved",
        "aceptado",
    }
    marker_text = marker.strip().lower() if isinstance(marker, str) else None
    if marker is True or marker_text in accepted_pass_markers:
        return [
            "[PREDICATE] condicion 6 'auditor_emitido' autocertificada como "
            "PASS/true: falso_verde (contrato dual, debe ser PENDING)"
        ]
    return []


def _as_number(value: Any) -> float | None:
    """Before: recibe un valor de contador potencialmente textual. During:
    rechaza booleanos y convierte números o strings numéricos a `float`. After:
    devuelve el número convertido o `None` si el valor no es numérico.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except (TypeError, ValueError):
            return None
    return None


def _predicate_coherence_findings(predicate: dict[str, Any]) -> list[str]:
    """Before: recibe el mapa PREDICATE normalizado de un informe estricto.
    During: contrasta los contadores de cierres y la forma del commit probado.
    After: devuelve findings de coherencia en el orden c4 y c5.
    """
    findings: list[str] = []
    closures = predicate.get("cierres_auditables")
    if isinstance(closures, dict):
        if "audited_before" not in closures or "audited_after" not in closures:
            findings.append(
                "[PREDICATE] cierres_auditables sin audited_before/audited_after"
            )
        else:
            audited_before = _as_number(closures["audited_before"])
            audited_after = _as_number(closures["audited_after"])
            if audited_before is None or audited_after is None:
                findings.append(
                    "[PREDICATE] cierres_auditables con "
                    "audited_before/after no numerico"
                )
            elif audited_after < audited_before:
                findings.append("[PREDICATE] audited_after < audited_before")

    suite = predicate.get("suite_final_verde")
    if isinstance(suite, dict):
        sha = suite.get("tested_commit_sha")
        if sha is None or not str(sha).strip():
            findings.append("[PREDICATE] suite_final_verde sin 'tested_commit_sha'")
        elif not _SHA_RE.match(str(sha).strip()):
            findings.append(
                "[PREDICATE] suite_final_verde tested_commit_sha no tiene forma de sha"
            )
    return findings


def _predicate_evidence_findings(payload: dict[str, Any]) -> list[str]:
    """Before: recibe un payload JSON ya parseado. During: valida, solo para
    informes v9 estrictos, las ocho condiciones con evidencia, el contrato dual
    del auditor y las coherencias de cierres y commit probado. After: devuelve
    findings `[PREDICATE] ...` en orden estable, o `[]` para históricos y
    payloads válidos.
    """
    if not _predicate_is_strict(payload):
        return []

    predicate = _predicate_map(payload)
    findings = [
        finding
        for condition in EVIDENCE_BEARING_CONDITIONS
        for finding in _condition_evidence_findings(condition, predicate)
    ]
    findings.extend(_dual_condition_findings(predicate))
    findings.extend(_predicate_coherence_findings(predicate))
    return findings


def check_predicate_evidence(batch_run_path: Path) -> list[str]:
    """Before: `batch_run_path` apunta a un informe JSON legible. During: lee
    el payload con tolerancia BOM y valida su evidencia PREDICATE. After:
    devuelve los findings puros de evidencia, o lanza ValueError si el JSON no
    contiene un objeto raíz.
    """
    payload = json.loads(Path(batch_run_path).read_text(encoding="utf-8-sig"))
    if not isinstance(payload, dict):
        raise ValueError(f"Expected a JSON object in {batch_run_path}")
    return _predicate_evidence_findings(payload)


def _ticket_index(payload: dict[str, Any]) -> set[str]:
    """Before: parsed batch_run payload. During: normalize `tickets` (dict keyed
    by id, list of {id,...}, or absent) into a flat id set. After: set of ticket
    ids that count as present in the canonical index (empty if absent/malformed).
    """
    tickets = payload.get("tickets")
    if tickets is None:
        return set()
    if isinstance(tickets, dict):
        return {str(key) for key in tickets}
    if isinstance(tickets, list):
        ids: set[str] = set()
        for entry in tickets:
            if isinstance(entry, dict) and entry.get("id") is not None:
                ids.add(str(entry["id"]))
        return ids
    return set()


def check_batch_run_accounting(batch_run_path: Path) -> list[str]:
    """Before: `batch_run_path` points to an existing batch_run JSON report.
    During: builds the `tickets{}` index (dict|list|absent-tolerant) and scans
    `group_stop_reports` for any `ticket` value missing from that index, then
    checks strict PREDICATE evidence. After: returns orphan GSR ticket ids plus
    `[PREDICATE] ...` evidence findings (empty list = clean). Consumers MUST
    not assume every returned item is a ticket id: evidence findings are
    strings with the `[PREDICATE] ` prefix.
    Raises OSError/json.JSONDecodeError if the file is unreadable or malformed
    JSON; the caller (CLI) is responsible for surfacing that as a hard failure.
    """
    payload = json.loads(Path(batch_run_path).read_text(encoding="utf-8-sig"))
    if not isinstance(payload, dict):
        raise ValueError(f"Expected a JSON object in {batch_run_path}")

    index = _ticket_index(payload)
    reports = payload.get("group_stop_reports") or []
    if not isinstance(reports, list):
        reports = []

    orphans: list[str] = []
    for report in reports:
        if not isinstance(report, dict):
            continue
        ticket = report.get("ticket")
        if ticket is None:
            continue
        ticket_str = str(ticket)
        if ticket_str not in index and ticket_str not in orphans:
            orphans.append(ticket_str)
    evidence = _predicate_evidence_findings(payload)
    return orphans + evidence


def _flight_name(payload: dict[str, Any]) -> str | None:
    """Batch-run flight citation, or None when absent.

    Before: parsed batch_run payload. During: reads the top-level `flight`
    field, falling back to `start_context_isolation.flight`. After: stripped
    non-empty string or None. Never raises.
    """
    flight = payload.get("flight")
    if not isinstance(flight, str) or not flight.strip():
        isolation = payload.get("start_context_isolation")
        if isinstance(isolation, dict) and isinstance(isolation.get("flight"), str):
            flight = isolation["flight"]
    if isinstance(flight, str) and flight.strip():
        return flight.strip()
    return None


def _predicate_claims_dag(payload: dict[str, Any]) -> bool:
    """True when PREDICATE conditions 1/2 claim `exit_code: 0`.

    Those conditions (`schema_valido`, `dag_aciclico`) are the ones computed
    by `validate_batch_dag.py <dag.json>`; a `0` here is an assertion that a
    DAG WAS validated. `N/A`/absent (the declared sin-DAG remedy) is NOT a
    claim. Never raises; malformed PREDICATE shapes simply do not claim.
    """
    predicate = payload.get("PREDICATE")
    if not isinstance(predicate, dict):
        return False
    for condition in ("schema_valido", "dag_aciclico"):
        entry = predicate.get(condition)
        if isinstance(entry, dict) and entry.get("exit_code") == 0:
            return True
    return False


def _resolve_flight_plans_root(batch_run_path: Path) -> Path | None:
    """Nearest ancestor directory of the report that owns a `flight_plans/`.

    Convention: the DAG-JSON of a flight lives at
    `<destino>/orchestrator_pipeline/flight_plans/`, so the report's own
    ancestor chain is the natural home tree. Returns None when no ancestor
    owns the directory (report inspected outside its tree); the caller then
    skips the flight check rather than guessing a universe.
    """
    try:
        current = Path(batch_run_path).resolve().parent
    except OSError:
        return None
    for _ in range(8):
        candidate = current / "flight_plans"
        if candidate.is_dir():
            return candidate
        if current.parent == current:
            break
        current = current.parent
    return None


def _dag_persisted(base: str, flight_plans_root: Path) -> bool:
    """True when a DAG-JSON matching `base` exists under `flight_plans/`.

    Matches by filename stem (the convention: `<flight>.json`, which the
    whole historical corpus obeys) or, as secondary insurance, by parsed
    top-level `name`/`id` fields. Malformed JSON files are skipped, never
    fatal: a burst of unreadable files must not masquerade as an absent DAG
    nor as a present one.
    """
    for dag in flight_plans_root.rglob("*.json"):
        if dag.stem == base:
            return True
        try:
            data = json.loads(dag.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        if str(data.get("name", "")) == base or str(data.get("id", "")) == base:
            return True
    return False


def _index_emitted_reports(
    reports_root: Path,
) -> tuple[set[str], set[str], list[str]]:
    """Indexa los `batch_run_*.json` presentes por sus senas de IDENTIDAD.

    Se separa de `check_batch_run_emitted` porque son dos responsabilidades
    distintas: esta LEE lo emitido, aquella decide quien falta.

    Before: `reports_root` existe y es un directorio.
    During: lee cada informe tolerando BOM (`utf-8-sig`). Solo lectura.
    After: devuelve (vuelos declarados, `prompt_sha256` referenciados, nombres
        de fichero). Un informe ilegible o no-dict aporta su NOMBRE pero no
        acredita identidad: no puede silenciar un hallazgo real.
    """
    emitted_flights: set[str] = set()
    emitted_shas: set[str] = set()
    report_names: list[str] = []
    for report in sorted(reports_root.glob("batch_run_*.json")):
        report_names.append(report.name)
        try:
            payload = json.loads(report.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        declared = str(payload.get("flight", "")).strip()
        if declared:
            emitted_flights.add(declared)
        isolation = payload.get("start_context_isolation")
        if isinstance(isolation, dict):
            sha = str(isolation.get("prompt_sha256", "")).strip()
            if sha:
                emitted_shas.add(sha)
    return emitted_flights, emitted_shas, report_names


def _glob_isolation_receipts(reports_root: Path):
    """Yield every isolation receipt: flat layout (`start_context_isolation*.json`)
    and per-flight directory layout (`start_context_isolation/**/receipt.json`).

    WOT-2026-068j: the orchestrator prompt now mandates a per-flight directory so
    that consecutive flights sharing the same `reports/` dir never collide.
    Consumers MUST read BOTH layouts; a reader that only scans the old pattern
    is blind to every per-flight receipt written after this change.

    Before: `reports_root` is the reports directory (may not exist).
    During: globs flat pattern `start_context_isolation*.json` and recursive
        pattern `start_context_isolation/**/receipt.json`.
    After: a generator yielding `(receipt_path, layout_type)` tuples where
        `layout_type` is `"flat"` or `"per_flight"`. Never raises.
    """
    root = Path(reports_root)
    if not root.is_dir():
        return
    for receipt in sorted(root.glob("start_context_isolation*.json")):
        yield (receipt, "flat")
    per_flight_root = root / "start_context_isolation"
    if per_flight_root.is_dir():
        for receipt in sorted(per_flight_root.rglob("receipt.json")):
            yield (receipt, "per_flight")


def check_batch_run_emitted(reports_root: Path) -> list[str]:
    """WOT-2026-066n: caza la AUSENCIA del batch_run, no solo su calidad.

    `check_batch_run_accounting` y `check_flight_plan_persisted` auditan los
    informes que EXISTEN. Un vuelo que nunca emitio el suyo no produce hallazgo:
    el bucle del llamante recorre cero elementos y el check pasa en silencio
    (medido 2026-09-07 en `prepush_check.py`, `glob("batch_run_*.json")`). Ese
    silencio es el que dejo `WOT-2026-064a` entregado pero NO AUDITABLE -- el
    `batch_run` es INPUT FAIL-CLOSED del auditor hermano
    (`audit_autonomous_ticket_batch.md` S.4), que ademas tiene PROHIBIDO
    reconstruirlo.

    La senal de que HUBO un vuelo es su receipt de aislamiento
    (`start_context_isolation*.json` o `start_context_isolation/<flight>/receipt.json`
    per WOT-2026-068j), que un vuelo autonomo debe traer resuelto ANTES de mutar
    nada: es el registro mas fiable de que una corrida existio. Un receipt
    `RESOLVED` sin su `batch_run` es un vuelo que corrio y no dejo su salida
    obligatoria.

    **Un informe se correlaciona por IDENTIDAD, no por nombre de fichero**
    (corregido 2026-09-07, mismo dia): la primera version globeaba
    `batch_run_*<flight>*.json` y daba 6 hallazgos sobre el corpus real, de los
    cuales **4 eran FALSOS**: el informe existia y declaraba su vuelo DENTRO
    (`20260810_G1` -> `batch_run_20260810T004827.json`), o compartia el
    `prompt_sha256` del recibo (`lote-A-20260805` ->
    `batch_run_20260805-0220.json`). Un guard de ausencia que acusa a quien SI
    cumplio produce fatiga de senal y acaba ignorandose, que es como perderlo.

    Orden de correlacion, de mas fuerte a mas debil: campo `flight` declarado en
    el informe; `prompt_sha256` compartido con el recibo (identidad
    criptografica del prompt sellado); y como ultimo recurso el nombre del
    fichero, que se conserva para los informes antiguos que no declaran ninguno
    de los dos.

    Censo REAL tras la correccion: 8 receipts RESOLVED, **2 sin su `batch_run`**
    (`FP-20260827-GUARDS` y `WOT-2026-064a`).

    Un receipt cuyo `status` NO es RESOLVED no acredita vuelo (PENDING = el
    vuelo se paro en el gate, que es el comportamiento correcto): no genera
    hallazgo.

    WOT-2026-068j: also scans `start_context_isolation/**/*.json` (per-flight
    directory layout) in addition to the legacy flat pattern.

    Before: `reports_root` es el directorio de reports del rol destino; puede no
        existir.
    During: lee cada recibo (tolerando BOM via `utf-8-sig`), toma su `flight` y
        busca un `batch_run_*<flight>*.json` hermano. Solo lectura.
    After: devuelve un finding por vuelo acreditado sin `batch_run` (lista vacia
        = ningun vuelo sin su salida). Nunca lanza: un receipt ilegible o
        malformado se ignora -- este guard mide AUSENCIA de batch_run, no
        integridad de receipts, y confundirlos convertiria un receipt roto en un
        falso hallazgo de vuelo sin salida.
    """
    reports_root = Path(reports_root)
    if not reports_root.is_dir():
        return []

    emitted_flights, emitted_shas, report_names = _index_emitted_reports(reports_root)

    findings: list[str] = []
    for receipt, _layout in _glob_isolation_receipts(reports_root):
        try:
            payload = json.loads(receipt.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        if str(payload.get("status", "")).strip().upper() != "RESOLVED":
            continue
        flight = str(payload.get("flight", "")).strip()
        if not flight:
            continue
        if flight in emitted_flights:
            continue
        receipt_sha = str(payload.get("prompt_sha256", "")).strip()
        if receipt_sha and receipt_sha in emitted_shas:
            continue
        if any(flight in name for name in report_names):
            continue
        findings.append(
            f"vuelo '{flight}' acreditado por {receipt.name} pero SIN su "
            "batch_run: la corrida no es auditable (input fail-closed del "
            "auditor hermano, WOT-2026-023v)"
        )
    return findings


def check_flight_plan_persisted(
    batch_run_path: Path, flight_plans_root: Path | None = None
) -> list[str]:
    """WOT-2026-058t: reject PREDICATE 1/2 `exit_code: 0` with no DAG-JSON.

    Before: `batch_run_path` points to an existing batch_run JSON report;
    `flight_plans_root` may be the destination's `flight_plans/` directory
    (resolved from the report's ancestor chain when None).
    During: extracts the flight citation; only a `FP-` flight whose PREDICATE
    claims conditions 1/2 succeeded is scrutinized against the tree.
    After: returns finding strings for each non-persisted flight plan (empty
    list = no verified-claim finding). Raises OSError/json.JSONDecodeError/
    ValueError on unreadable or malformed JSON, matching the GSR function.
    """
    payload = json.loads(Path(batch_run_path).read_text(encoding="utf-8-sig"))
    if not isinstance(payload, dict):
        raise ValueError(f"Expected a JSON object in {batch_run_path}")

    flight = _flight_name(payload)
    if not flight or not flight.startswith("FP-"):
        return []
    if not _predicate_claims_dag(payload):
        return []

    if flight_plans_root is None:
        flight_plans_root = _resolve_flight_plans_root(batch_run_path)
    if flight_plans_root is None:
        return []

    base = flight.split(" (", 1)[0]
    if _dag_persisted(base, Path(flight_plans_root)):
        return []
    return [
        f"PREDICATE condiciones 1/2 citan el flight plan '{flight}' "
        f"(validate_batch_dag.py, exit_code 0) pero no existe DAG-JSON con "
        f"stem '{base}' bajo {flight_plans_root}: exit_code 0 sobre un "
        f"comando que no se pudo ejecutar (WOT-2026-058t)"
    ]


def build_parser() -> argparse.ArgumentParser:
    """Before: none. During: define CLI. After: parser accepting a positional
    path or --file (both resolving to the same batch_run.json target) plus
    an optional --flight-plans-root."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "batch_run",
        nargs="?",
        default=None,
        help="Path to batch_run_<ts>.json (positional).",
    )
    parser.add_argument(
        "--file",
        dest="file",
        default=None,
        help="Path to batch_run_<ts>.json (alternative to the positional arg).",
    )
    parser.add_argument(
        "--flight-plans-root",
        dest="flight_plans_root",
        default=None,
        help=(
            "Path to the destination 'flight_plans/' tree (WOT-2026-058t). "
            "Default: resolved from the report's own ancestor chain."
        ),
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Before: argv optional. During: resolve target path, run the GSR-subset
    check and the WOT-2026-058t flight-plan-persisted check. After: exit 0 if
    clean on both; exit 1 printing each orphan ticket and/or each unreferenced
    flight plan by name otherwise; exit 2 on missing/invalid path or malformed
    JSON (usage error, not a gate finding)."""
    args = build_parser().parse_args(argv)
    target = args.file or args.batch_run
    if not target:
        print("[check-batch-run-accounting] ERROR: no batch_run path given.")
        return 2

    path = Path(target)
    if not path.exists():
        print(f"[check-batch-run-accounting] ERROR: file not found: {path}")
        return 2

    try:
        items = check_batch_run_accounting(path)
        gsr = [item for item in items if not item.startswith("[PREDICATE] ")]
        pred = [item for item in items if item.startswith("[PREDICATE] ")]
        flight_plans_root = (
            Path(args.flight_plans_root) if args.flight_plans_root else None
        )
        plan_findings = check_flight_plan_persisted(path, flight_plans_root)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"[check-batch-run-accounting] ERROR: unreadable/invalid JSON: {exc}")
        return 2

    failures: list[str] = []
    if gsr:
        failures.append(
            "[check-batch-run-accounting] ERROR: orphan GSR ticket(s) "
            "absent from tickets{}:"
        )
        failures.extend(f"    {ticket}" for ticket in gsr)
    if pred:
        failures.append(
            "[check-batch-run-accounting] ERROR: PREDICATE evidence (WOT-2026-051d):"
        )
        failures.extend(f"    {finding}" for finding in pred)
    if plan_findings:
        failures.append(
            "[check-batch-run-accounting] ERROR: PREDICATE condiciones 1/2 citan "
            "un flight plan que no esta persistido (WOT-2026-058t):"
        )
        failures.extend(f"    {finding}" for finding in plan_findings)

    for line in failures:
        print(line)

    if failures:
        return 1

    print(
        "[check-batch-run-accounting] OK: every GSR ticket is in tickets{} "
        "and every claimed flight plan is persisted."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
