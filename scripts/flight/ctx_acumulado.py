"""Mide el contexto acumulado de una coordinadora en transcripts JSONL.

Before: se reciben uno o mas directorios de proyecto y marcadores que identifican
    la sesion por su primer mensaje de usuario, o un transcript concreto por ruta;
    los transcripts se leen solamente.
During: se suman los tokens actuales y los tramos cerrados por compactacion, y se
    aplica el umbral de preparacion o de cierre.
After: se imprime una medicion; rc 0 es OK, rc 3 PREPARA, rc 4 CERRAR_Y_SALTAR
    y rc 2 indica que ningun transcript coincide con los marcadores.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import re
import sys
from pathlib import Path
from typing import Any


class TranscriptUnreadableError(ValueError):
    """Indica JSON invalido no atribuible a una ultima linea truncada."""


HITO = 500_000


def _read_json_records(path: Path) -> list[dict[str, Any]]:
    """Before: `path` es un transcript JSONL legible.

    During: lee cada linea y distingue corrupcion intermedia de truncado final.
    After: devuelve eventos interpretables o propaga la corrupcion intermedia.
    """
    records: list[dict[str, Any]] = []
    with path.open(encoding="utf-8") as handle:
        lines = handle.readlines()
        for index, line in enumerate(lines):
            if not line.strip():
                continue
            try:
                value = json.loads(line)
            except (TypeError, ValueError) as exc:
                if index != len(lines) - 1 or line.endswith(("\n", "\r")):
                    raise TranscriptUnreadableError(
                        f"linea JSON invalida en {path.name}:{index + 1}"
                    ) from exc
                continue
            if isinstance(value, dict):
                records.append(value)
    return records


def _json_records(path: Path) -> list[dict[str, Any]]:
    """Before: `path` es un transcript JSONL legible.

    During: delega la lectura al lector que aplica la regla de truncado final.
    After: devuelve los eventos interpretables; propaga la corrupcion intermedia.
    """
    return _read_json_records(path)


def _content_text(value: object) -> str:
    """Before: `value` es el contenido del primer mensaje de usuario.

    During: conserva texto y serializa contenido estructurado de forma estable.
    After: devuelve el texto sobre el que se buscan los marcadores.
    """
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _first_user_text(records: list[dict[str, Any]]) -> str:
    """Before: `records` contiene eventos de un transcript.

    During: localiza el primer evento de usuario y extrae su contenido.
    After: devuelve una cadena vacía si no existe un mensaje de usuario.
    """
    for record in records:
        message = record.get("message")
        is_user = record.get("type") == "user" or (
            isinstance(message, dict) and message.get("role") == "user"
        )
        if is_user:
            content = message.get("content") if isinstance(message, dict) else None
            return _content_text(content)
    return ""


def _token_value(usage: object, key: str) -> int:
    """Before: `usage` es un mapping opcional de contadores.

    During: acepta solo enteros no negativos para evitar sumar valores corruptos.
    After: devuelve el contador válido o cero.
    """
    if not isinstance(usage, dict):
        return 0
    value = usage.get(key, 0)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return value


def _assistant_usage(record: dict[str, Any]) -> int | None:
    """Before: `record` puede ser un evento assistant.

    During: identifica el rol y suma los tres contadores de entrada.
    After: devuelve el total o None cuando el evento no aporta uso.
    """
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if (
        record.get("isApiErrorMessage") is True
        or content == "<synthetic>"
        or record.get("type") == "synthetic"
    ):
        return None
    if record.get("type") != "assistant" and not (
        isinstance(message, dict) and message.get("role") == "assistant"
    ):
        return None
    usage = message.get("usage") if isinstance(message, dict) else None
    if not isinstance(usage, dict):
        return None
    total = sum(
        _token_value(usage, key)
        for key in (
            "input_tokens",
            "cache_read_input_tokens",
            "cache_creation_input_tokens",
        )
    )
    return total if total > 0 else None


def _compact_pre(record: dict[str, Any], default_pre: int) -> int | None:
    """Before: `record` es un evento de sistema potencialmente compacto.

    During: lee `compactMetadata.preTokens` y aplica el valor por defecto si falta.
    After: devuelve el preTokens, el default o None si no es compact_boundary.
    """
    if record.get("subtype") != "compact_boundary":
        return None
    metadata = record.get("compactMetadata")
    pre_tokens = metadata.get("preTokens") if isinstance(metadata, dict) else None
    if (
        isinstance(pre_tokens, int)
        and not isinstance(pre_tokens, bool)
        and pre_tokens > 0
    ):
        return pre_tokens
    return default_pre


def _measure(path: Path, default_pre: int) -> dict[str, Any]:
    """Before: `path` es un transcript que coincide con un marcador.

    During: mide usos assistant, compactaciones marcadas y caídas no marcadas.
    After: devuelve la medición sin escribir el transcript.
    """
    records = _json_records(path)
    usages: list[int] = []
    pre_tokens: list[int] = []
    compact_positions: list[int] = []
    for record in records:
        compact = _compact_pre(record, default_pre)
        if compact is not None:
            compact_positions.append(len(usages))
            pre_tokens.append(compact)
        usage = _assistant_usage(record)
        if usage is not None:
            usages.append(usage)
    estimated = 0
    for index in range(1, len(usages)):
        dropped_by_half = usages[index] < usages[index - 1] * 0.5
        boundary_nearby = any(
            abs(index - position) <= 3 for position in compact_positions
        )
        if dropped_by_half and not boundary_nearby:
            pre_tokens.append(default_pre)
            estimated += 1
    return {
        "file": path.name[:8],
        "msgs": len(usages),
        "now": usages[-1] if usages else 0,
        "pre": pre_tokens,
        "estimated": estimated,
    }


def _transcript_paths(project_dirs: list[Path]) -> list[Path]:
    """Before: `project_dirs` son los directorios declarados por CLI.

    During: recoge solo ficheros JSONL directos y deduplica rutas resueltas.
    After: devuelve rutas ordenadas de forma determinista.
    """

    def resolved_or_original(path: Path) -> Path:
        """Before: `path` es un transcript descubierto.

        During: intenta resolverlo para deduplicar rutas.
        After: devuelve la ruta resuelta o la original si el sistema no puede resolverla.
        """
        try:
            return path.resolve()
        except OSError:
            return path

    paths: dict[Path, Path] = {}
    for directory in project_dirs:
        if not directory.is_dir():
            continue
        for path in directory.glob("*.jsonl"):
            paths[resolved_or_original(path)] = path
    return sorted(paths.values(), key=lambda item: str(item))


def _emit_alert(
    alert_ops_dir: Path, dry_run: bool, accumulated: int, compactations: int
) -> int:
    """Before: rc 4 ha sido decidido y `alert_ops_dir` fue solicitado.

    During: carga `comms_alert.py` junto a este script y emite un aviso urgente.
    After: devuelve el rc del aviso o 2 si no se pudo cargar/ejecutar.
    """
    alert_path = Path(__file__).resolve().with_name("comms_alert.py")
    try:
        print(
            f"ALERTA URGENTE: CERRAR_Y_SALTAR acumulado={accumulated} "
            f"compactaciones={compactations}"
        )
        spec = importlib.util.spec_from_file_location("flight_comms_alert", alert_path)
        if spec is None or spec.loader is None:
            raise ImportError("no se pudo crear el cargador de comms_alert.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.configure(str(alert_ops_dir))
        return int(
            module.event(
                "ctx_cerrar_y_saltar",
                "URGENTE",
                "Vuelo ?",
                f"CERRAR_Y_SALTAR: acumulado={accumulated} compactaciones={compactations}",
                False,
                dry_run,
            )
        )
    except (AttributeError, ImportError, OSError, TypeError, ValueError) as exc:
        print(f"ERROR: no se pudo emitir el aviso URGENTE: {exc}", file=sys.stderr)
        return 2


def _parser() -> argparse.ArgumentParser:
    """Before: no se requiere estado externo.

    During: construye el parser del contrato CLI.
    After: devuelve un parser con project-dir/marker legacy opcionales y transcript.
    """
    parser = argparse.ArgumentParser()
    parser.add_argument("--project-dir", type=Path, action="append", default=[])
    parser.add_argument("--transcript", type=Path, default=None)
    parser.add_argument("--marker", action="append", default=[])
    parser.add_argument("--default-pre", type=int, default=HITO)
    parser.add_argument("--hito", type=int, default=HITO)
    parser.add_argument("--prepare-at", type=int, default=None)
    parser.add_argument("--require-single", action="store_true", default=False)
    parser.add_argument("--marker-exact", action="store_true", default=False)
    parser.add_argument("--alert-ops-dir", type=Path, default=None)
    parser.add_argument("--alert-dry-run", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:  # noqa: C901
    """Before: argv contiene los directorios, marcadores y umbrales del vuelo.

    During: selecciona transcripts, imprime la tabla y opcionalmente avisa en rc 4.
    After: devuelve 0/2/3/4/5/6/7 segun la lectura y la entrega del aviso.
    """
    args = _parser().parse_args(argv)
    if args.transcript is None and not args.project_dir:
        print("ERROR: se requiere --transcript o --project-dir", file=sys.stderr)
        return 2
    if args.default_pre <= 0:
        print("ERROR: default-pre debe ser positivo", file=sys.stderr)
        return 2
    if args.hito <= 0:
        print("ERROR: hito debe ser positivo", file=sys.stderr)
        return 2
    if args.prepare_at is not None and not 0 < args.prepare_at < args.hito:
        print("ERROR: prepare-at debe estar entre 1 y hito-1", file=sys.stderr)
        return 2
    measurements: list[dict[str, Any]] = []
    unreadable: str | None = None
    marker_values = [marker for marker in args.marker if marker]
    paths = (
        [args.transcript]
        if args.transcript is not None
        else _transcript_paths(args.project_dir)
    )
    for path in paths:
        try:
            records = _json_records(path)
            text = _first_user_text(records)
            matches = args.transcript is not None or any(
                (re.search(re.escape(marker) + r"(?![\w])", text) is not None)
                if args.marker_exact
                else marker in text
                for marker in marker_values
            )
            if matches:
                measurements.append(_measure(path, args.default_pre))
        except (OSError, UnicodeDecodeError, ValueError) as exc:  # noqa: PERF203
            unreadable = str(exc)
    if unreadable is not None:
        print(f"ERROR: transcript ilegible o corrupto: {unreadable}", file=sys.stderr)
        return 6
    if not measurements:
        print("ERROR: ningun transcript casa con los marcadores", file=sys.stderr)
        return 2
    if args.require_single and len(measurements) > 1:
        print("ERROR: lectura ambigua: mas de un transcript coincide", file=sys.stderr)
        return 7

    total_pre = sum(sum(item["pre"]) for item in measurements)
    accumulated_now = sum(item["now"] for item in measurements)
    accumulated = total_pre + accumulated_now
    compactations = sum(len(item["pre"]) for item in measurements)
    live_now = max(item["now"] for item in measurements)
    print(
        f"{'sesion':8} {'msgs':>5} {'actual':>8} {'compact':>7} {'suma_pre':>9} {'estimadas':>9}"
    )
    for item in measurements:
        print(
            f"{item['file']:8} {item['msgs']:5} {item['now']:8} "
            f"{len(item['pre']):7} {sum(item['pre']):9} {item['estimated']:9}"
        )
    estimated = sum(item["estimated"] for item in measurements)
    print(
        f"ACUMULADO = tramo={live_now} + suma(pre y otros tramos)="
        f"{accumulated_now + total_pre - live_now} = acumulado={accumulated} tokens; "
        f"compactaciones={compactations} (estimadas a {args.default_pre}: {estimated})"
    )
    if compactations >= 1 or live_now >= args.hito:
        alert_rc = 0
        if args.alert_ops_dir is not None:
            alert_rc = _emit_alert(
                args.alert_ops_dir, args.alert_dry_run, accumulated, compactations
            )
        if alert_rc == 2:
            print("ERROR: aviso urgente fallido", file=sys.stderr)
            return 2
        print("ESTADO: CERRAR_Y_SALTAR")
        return 4
    if args.prepare_at is not None and live_now >= args.prepare_at:
        print("ESTADO: PREPARA")
        return 3
    if not any(item["msgs"] for item in measurements):
        print("ERROR: lectura vacia: cero eventos de uso", file=sys.stderr)
        return 5
    print("ESTADO: OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
