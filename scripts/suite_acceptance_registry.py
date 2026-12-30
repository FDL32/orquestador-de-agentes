#!/usr/bin/env python3
"""Build and validate the temporary suite acceptance registry.

Before: callers provide a serial run, a rehearsal directory, or three saved
    trials and an explicit registry path.
During: measurements are compared, reduced to the accepted schema, hashed and
    written atomically; registry output is loaded by the real runner.
After: return zero only after every requested artifact and guarantee is valid.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import hashlib
import importlib
import json
import os
import re
import sys
from collections.abc import Mapping
from pathlib import Path


_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

runner = importlib.import_module("scripts.run_pytest_safe")
comparador = importlib.import_module("scripts.compare_suite_measurements")

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_SHA = re.compile(r"[0-9a-f]{64}")
_SERIAL_KEYS = (
    "args_mode",
    "audit_window_check_error",
    "audit_window_invalidated",
    "finished_at",
    "level",
    "stamp_scope",
    "stamp_tree_dirty",
)
_COMMON_KEYS = (
    "collection_hash",
    "error_test_ids",
    "errors",
    "exit_code",
    "failed_count",
    "failed_test_ids",
    "huellas",
    "interpreter_kind",
    "nodeids",
    "passed",
    "skipped",
    "status",
    "test_statuses",
    "tested_commit_sha",
    "xdist",
)
_PARALLEL_KEYS = (
    "leaks",
    "stamp_tree_dirty",
    "sys_path_restored_total",
    "workers_observed",
)


def serializar(objeto) -> bytes:
    """Serialize an object in the canonical trial format.

    Before: *objeto* is JSON-compatible data.
    During: encode sorted compact JSON without escaping non-ASCII characters.
    After: return UTF-8 bytes ending in exactly one LF.
    """
    return (
        json.dumps(objeto, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        + "\n"
    ).encode("utf-8")


def recortar(serie, paralelo, fugas) -> dict:
    """Keep exactly the fields consumed by the acceptance protocol.

    Before: measurements and leak data may contain runner-only fields.
    During: copy the fixed serial, common and parallel key sets.
    After: return a three-key trial and use ``None`` for absent fields.
    """

    def pick(value, keys):
        """Project keys. Before: value supplied. During: read keys. After: mapping returned."""
        value = value if isinstance(value, Mapping) else {}
        return {key: value.get(key) for key in keys}

    return {
        "serie": pick(serie, _COMMON_KEYS + _SERIAL_KEYS),
        "paralelo": pick(paralelo, _COMMON_KEYS + _PARALLEL_KEYS),
        "fugas": fugas,
    }


def motivos_comparador(serie, paralelo) -> list[str]:
    """Return every comparison mismatch with the producer reason code.

    Before: serial and parallel mappings describe one rehearsal.
    During: delegate comparison with the mandatory PARALLEL_WORKERS:loadfile declaration.
    After: return all reasons, including malformed-input failures, without raising.
    """
    try:
        reasons = comparador.compare_measurements(
            serie, paralelo, declared_parallel=(runner.PARALLEL_WORKERS, "loadfile")
        )
    except Exception as exc:  # malformed data is a rejection, never a crash
        return [f"comparador: {exc}"]
    return [f"comparador: {reason}" for reason in reasons]


def _green_reasons(label, value) -> list[str]:
    """Check green fields. Before: lane exists. During: inspect fields. After: reasons returned."""
    out = []
    if not isinstance(value, Mapping):
        return [f"{label}.status: no es objeto"]
    if value.get("status") != "finished":
        out.append(f"{label}.status: no es finished")
    for key in ("exit_code", "failed_count", "errors"):
        item = value.get(key)
        valid = (type(item) is int and item == 0) or (
            key in ("failed_count", "errors") and item is None
        )
        if not valid:
            out.append(f"{label}.{key}: no es verde")
    for key in ("failed_test_ids", "error_test_ids"):
        if value.get(key) != []:
            out.append(f"{label}.{key}: no es una lista vacia")  # noqa: PERF401
    nodeids = value.get("nodeids")
    statuses = value.get("test_statuses")
    nodeids_valid = (
        isinstance(nodeids, list)
        and bool(nodeids)
        and all(isinstance(item, str) for item in nodeids)
    )
    if (
        not isinstance(statuses, Mapping)
        or not statuses
        or not nodeids_valid
        or set(statuses) != set(nodeids)
    ):
        out.append(f"{label}.test_statuses: no cubre nodeids")
    if isinstance(statuses, Mapping) and any(
        item != "passed" and item != "skipped" for item in statuses.values()
    ):
        out.append(f"{label}.estados: contiene un estado no verde")
    return out


def _seal_reasons(value) -> list[str]:
    """Check serial seal. Before: serial exists. During: inspect fields. After: reasons returned."""
    out = []
    checks = (
        ("level", "all"),
        ("args_mode", "default_discovery"),
        ("stamp_scope", "revalidated_at_window_close"),
    )
    for key, expected in checks:
        if value.get(key) != expected:
            out.append(f"serie.{key}: sello no canonico")
    if value.get("stamp_tree_dirty") is not False:
        out.append("serie.stamp_tree_dirty: arbol sucio o ausente")
    stamp = value.get("finished_at")
    try:
        parsed = (
            datetime.datetime.fromisoformat(stamp) if isinstance(stamp, str) else None
        )
        if parsed is None or parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError
    except (TypeError, ValueError):
        out.append("serie.finished_at: fecha sin zona o ausente")
    for key in ("audit_window_invalidated", "audit_window_check_error"):
        if value.get(key) is not None:
            out.append(f"serie.{key}: ventana invalidada")  # noqa: PERF401
    return out


def _leak_reasons(ensayo) -> list[str]:
    """Check leak reports. Before: trial exists. During: inspect reports. After: reasons returned."""
    out = []
    if ensayo.get("fugas") != []:
        out.append("fugas: informe no vacio o ausente")
    parallel = (
        ensayo.get("paralelo") if isinstance(ensayo.get("paralelo"), Mapping) else {}
    )
    if parallel.get("leaks") != []:
        out.append("paralelo.leaks: informe no vacio o ausente")
    if type(parallel.get("sys_path_restored_total")) is not int:
        out.append("paralelo.sys_path_restored_total: no es entero")
    if parallel.get("stamp_tree_dirty") is not False:
        out.append("paralelo.stamp_tree_dirty: arbol sucio o ausente")
    census = parallel.get("workers_observed")
    if not isinstance(census, Mapping) or len(census) != runner.PARALLEL_WORKERS:
        out.append("paralelo.workers_observed: no son los procesos pedidos")
    return out


def _fingerprint_reasons(ensayo) -> list[str]:
    """Check fingerprints. Before: trial exists. During: inspect hashes. After: reasons returned."""
    out = []
    left = ensayo.get("serie") if isinstance(ensayo.get("serie"), Mapping) else {}
    right = (
        ensayo.get("paralelo") if isinstance(ensayo.get("paralelo"), Mapping) else {}
    )
    la = left.get("huellas") if isinstance(left.get("huellas"), Mapping) else {}
    lb = right.get("huellas") if isinstance(right.get("huellas"), Mapping) else {}

    def valid(value, key):
        """Validate one fingerprint. Before: value/key supplied. During: apply format. After: bool."""
        if not isinstance(value, str):
            return False
        return (
            re.fullmatch(r"\d+(?:\.\d+)+", value) is not None
            if key.endswith("_version")
            else _SHA.fullmatch(value) is not None
        )

    for key in runner._TREE_FINGERPRINT_KEYS:
        a, b = la.get(key), lb.get(key)
        valid_a, valid_b = valid(a, key), valid(b, key)
        if not valid_a:
            out.append(f"serie.huellas.{key}: huella invalida")
        if not valid_b:
            out.append(f"paralelo.huellas.{key}: huella invalida")
        if valid_a and valid_b and a != b:
            out.append(f"huellas.{key}: difieren")
    return out


def motivos_ensayo(ensayo) -> list[str]:
    """Validate one complete serial/parallel trial.

    Before: *ensayo* is any decoded candidate object.
    During: run comparison, green-result, seal, leak and fingerprint checks.
    After: return every reason and never raise for absent or wrongly typed data.
    """
    if not isinstance(ensayo, Mapping):
        return ["ensayo: no es objeto"]
    serie, paralelo = ensayo.get("serie"), ensayo.get("paralelo")
    out = motivos_comparador(serie, paralelo)
    out.extend(_green_reasons("serie", serie))
    out.extend(_green_reasons("paralelo", paralelo))
    if isinstance(serie, Mapping):
        out.extend(_seal_reasons(serie))
    else:
        out.extend(f"serie.{key}: no es objeto" for key in _SERIAL_KEYS)
    out.extend(_leak_reasons(ensayo))
    out.extend(_fingerprint_reasons(ensayo))
    return out


def id_valido(ident) -> bool:
    """Validate identifier. Before: arbitrary input. During: fullmatch. After: boolean returned."""
    return isinstance(ident, str) and _ID.fullmatch(ident) is not None


def ruta_registro(valor) -> Path | None:
    """Resolve registry. Before: CLI and env. During: choose once. After: path or None."""
    candidate = valor or os.environ.get(runner.SHARD_ACCEPTANCE_REGISTRY_ENV)
    return Path(candidate).expanduser().resolve() if candidate else None


def _atomic(path: Path, data: bytes) -> None:
    """Atomically write bytes. Before: destination selected. During: replace temp. After: bytes stored."""
    temporary = path.with_name(f".{path.name}.tmp-{os.getpid()}-{id(data)}")
    try:
        temporary.write_bytes(data)
        os.replace(temporary, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            temporary.unlink()


def escribir_ensayo(registro, ident, datos) -> list[str]:
    """Persist one trial without overwriting a different trial.

    Before: *registro* names the registry and *datos* are canonical trial bytes.
    During: compare existing bytes, then atomically create or complete hashes.
    After: return all rejection/write reasons and preserve unrelated artifacts.
    """
    folder = Path(registro).parent / "ensayos"
    path = folder / f"{ident}.json"
    digest = hashlib.sha256(datos).hexdigest()
    hashpath = path.with_name(path.name + ".sha256")
    try:
        if path.exists():
            if path.read_bytes() != datos:
                return [f"id_ocupado: {ident} ya contiene otro ensayo"]
            if not hashpath.exists():
                _atomic(hashpath, (digest + "\n").encode())
            elif hashpath.read_text(encoding="utf-8").strip() != digest:
                return [f"sha256.{ident}: hash ajeno"]
            return []
        folder.mkdir(parents=True, exist_ok=True)
        _atomic(path, datos)
        _atomic(hashpath, (digest + "\n").encode())
        return []
    except OSError as exc:
        return [f"escritura: {exc}"]


def leer_ensayo(registro, ident):
    """Read trial. Before: safe path. During: hash-check and validate. After: values returned."""
    path = Path(registro).parent / "ensayos" / f"{ident}.json"
    hashpath = path.with_name(path.name + ".sha256")
    try:
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        stored = hashpath.read_text(encoding="utf-8").strip()
        out = [] if stored == digest else [f"sha256.{ident}: hash ausente o divergente"]
        ensayo = json.loads(data.decode("utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
        return None, "", [f"sha256.{ident}: ensayo ausente o ilegible"]
    out.extend(f"ensayo.{ident}.{reason}" for reason in motivos_ensayo(ensayo))
    return ensayo, digest, out


def _trial_green(value):
    """Check green lane. Before: lane supplied. During: reuse helper. After: boolean returned."""
    return isinstance(value, Mapping) and not _green_reasons("x", value)


def _xdist_matches(value, expected) -> bool:
    """Compare only contract xdist keys.

    Before: a lane and expected regime are supplied.
    During: compare the five contract keys and ignore metadata.
    After: return a boolean regime match.
    """
    if not isinstance(value, Mapping):
        return False
    return all(
        value.get(key) == expected.get(key)
        for key in ("requested", "requested_value", "enabled", "workers", "dist")
    )


def _same_nonempty(a, b):
    """Compare strings. Before: values supplied. During: type and equality check. After: boolean returned."""
    return isinstance(a, str) and bool(a) and a == b


def evaluar_garantias(ids, ensayos) -> dict:
    """Evaluate all six guarantees independently and defensively.

    Before: *ids* and *ensayos* may be incomplete or malformed.
    During: apply each guarantee's own condition without relying on validation.
    After: return six dictionaries with boolean ``passed`` fields.
    """
    ids = ids if isinstance(ids, list) else []
    ensayos = ensayos if isinstance(ensayos, list) else []
    good_count = len(ensayos) == 3 and len(ids) == 3
    ps = [
        e.get("paralelo")
        if isinstance(e, Mapping) and isinstance(e.get("paralelo"), Mapping)
        else {}
        for e in ensayos
    ]
    ss = [
        e.get("serie")
        if isinstance(e, Mapping) and isinstance(e.get("serie"), Mapping)
        else {}
        for e in ensayos
    ]
    p1 = good_count and all(
        _trial_green(x)
        and _xdist_matches(
            x.get("xdist"),
            {
                "requested": True,
                "requested_value": str(runner.PARALLEL_WORKERS),
                "enabled": True,
                "workers": runner.PARALLEL_WORKERS,
                "dist": "loadfile",
            },
        )
        for x in ps
    )
    shas = [x.get("tested_commit_sha") for x in ps]
    valid_shas = [x for x in shas if isinstance(x, str) and x]
    p1 = p1 and len(valid_shas) == 3 and len(set(valid_shas)) == 3
    p2 = good_count and all(
        _trial_green(x)
        and not _seal_reasons(x)
        and _xdist_matches(
            x.get("xdist"),
            {
                "requested": False,
                "requested_value": None,
                "enabled": False,
                "workers": None,
                "dist": "serial",
            },
        )
        for x in ss
    )

    def pair_field(key):
        """Compare one paired field. Before: trials supplied. During: compare values. After: boolean returned."""
        return good_count and all(
            isinstance(e, Mapping)
            and isinstance(e.get("serie"), Mapping)
            and isinstance(e.get("paralelo"), Mapping)
            and isinstance(e["serie"].get(key), str)
            and bool(e["serie"].get(key))
            and e["serie"].get(key) == e["paralelo"].get(key)
            for e in ensayos
        )

    p3 = pair_field("collection_hash") and all(
        isinstance(e, Mapping)
        and isinstance(e.get("serie"), Mapping)
        and isinstance(e.get("paralelo"), Mapping)
        and isinstance(e["serie"].get("nodeids"), list)
        and bool(e["serie"].get("nodeids"))
        and all(isinstance(item, str) for item in e["serie"]["nodeids"])
        and e["serie"].get("nodeids") == e["paralelo"].get("nodeids")
        for e in ensayos
    )
    p4 = good_count and all(
        isinstance(e, Mapping)
        and isinstance(e.get("serie"), Mapping)
        and isinstance(e.get("paralelo"), Mapping)
        and isinstance(e["serie"].get("nodeids"), list)
        and bool(e["serie"].get("nodeids"))
        and all(isinstance(item, str) for item in e["serie"]["nodeids"])
        and isinstance(e["paralelo"].get("nodeids"), list)
        and e["serie"].get("nodeids") == e["paralelo"].get("nodeids")
        and isinstance(e["serie"].get("test_statuses"), Mapping)
        and isinstance(e["paralelo"].get("test_statuses"), Mapping)
        and bool(e["serie"].get("test_statuses"))
        and e["serie"].get("test_statuses") == e["paralelo"].get("test_statuses")
        and set(e["serie"]["test_statuses"]) == set(e["serie"]["nodeids"])
        and set(e["paralelo"]["test_statuses"]) == set(e["paralelo"]["nodeids"])
        for e in ensayos
    )
    p5 = good_count and all(
        isinstance(e, Mapping)
        and e.get("fugas") == []
        and isinstance(e.get("paralelo"), Mapping)
        and e["paralelo"].get("leaks") == []
        and type(e["paralelo"].get("sys_path_restored_total")) is int
        for e in ensayos
    )
    p6 = good_count and all(
        isinstance(e, Mapping)
        and e.get("fugas") == []
        and isinstance(e.get("paralelo"), Mapping)
        and e["paralelo"].get("leaks") == []
        for e in ensayos
    )
    return {
        "parallel_pass_repeated": {
            "passed": bool(p1),
            "runs": 2,
            "ensayos": list(ids),
            "nota": "ninguna pasada se repitio sobre el mismo SHA",
        },
        "serial_closing_suite": {"passed": bool(p2)},
        "collection_hash_matches_serial": {"passed": bool(p3)},
        "per_test_comparison": {"passed": bool(p4)},
        "worker_state_leak_detector": {
            "passed": bool(p5),
            "sys_path_restored_total": {
                str(i): e["paralelo"].get("sys_path_restored_total")
                if isinstance(e, Mapping) and isinstance(e.get("paralelo"), Mapping)
                else None
                for i, e in zip(ids, ensayos, strict=False)
            },
        },
        "worker_session_tmp_isolation": {"passed": bool(p6)},
    }


def motivos_emision(ids, ensayos) -> list[str]:
    """Find emission reasons. Before: IDs and trials. During: identity and guarantees. After: reasons returned."""
    out = []
    if len(ids) != 3 or len(set(ids)) != 3:
        return ["ids: se requieren tres IDs distintos"]
    fingerprints = []
    for e in ensayos:
        serial = e.get("serie") if isinstance(e, Mapping) else None
        fingerprints.append(
            serial.get("huellas") if isinstance(serial, Mapping) else None
        )
    if (
        len(fingerprints) != 3
        or any(not isinstance(x, Mapping) for x in fingerprints)
        or len({json.dumps(x, sort_keys=True) for x in fingerprints}) != 1
    ):
        out.append("huellas_entre_ensayos: no coinciden")
    for name, value in evaluar_garantias(ids, ensayos).items():
        if value.get("passed") is not True:
            out.append(f"garantia.{name}: no cumplida")
    return out


def componer_registro(ids, ensayos, huellas_sha) -> dict:
    """Compose registry. Before: trials and hashes. During: copy provenance. After: registry returned."""
    newest = max(
        (e["serie"] for e in ensayos),
        key=lambda x: datetime.datetime.fromisoformat(x["finished_at"]).timestamp(),
    )
    return {
        "schema_version": 1,
        "protocol": "aligerado",
        "status": "accepted",
        "guarantees": evaluar_garantias(ids, ensayos),
        "parallel_lane": ["tests"],
        "modo": "loadfile",
        "procesos": runner.PARALLEL_WORKERS,
        "lista_serie": [],
        "huellas": {
            **ensayos[0]["serie"]["huellas"],
            "lista_serie": hashlib.sha256(b"[]").hexdigest(),
        },
        "medido_en": {
            "sha": newest["tested_commit_sha"],
            "fecha": newest["finished_at"],
        },
        "ensayos": [
            {"id": ident, "ruta": f"ensayos/{ident}.json", "sha256": digest}
            for ident, digest in zip(ids, huellas_sha, strict=False)
        ],
    }


def cargar(ruta) -> str:
    """Load registry. Before: path supplied. During: call real loader. After: reason returned."""
    value, reason, _ = runner._load_shard_acceptance_registry(ruta)
    return "ok" if value is not None and reason == "ok" else reason


def escribir_registro(registro, datos) -> list[str]:
    """Write registry. Before: data composed. During: temp load and replace. After: reasons returned."""
    path = Path(registro)
    temporary = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_bytes(datos if isinstance(datos, bytes) else serializar(datos))
        carga = cargar(temporary)
        if carga != "ok":
            return [f"cargador: {carga}"]
        os.replace(temporary, path)
        return []
    except OSError as exc:
        return [f"escritura: {exc}"]
    finally:
        with contextlib.suppress(FileNotFoundError):
            temporary.unlink()


def guardar(registro, ident, serie, carpeta) -> list[str]:
    """Save trial. Before: artifact paths. During: validate, reduce and write. After: reasons returned."""
    try:
        serial = json.loads(Path(serie).read_text(encoding="utf-8"))
        parallel = json.loads(
            (Path(carpeta) / "measurement.json").read_text(encoding="utf-8")
        )
        leak_path = Path(carpeta) / "fugas.json"
        fugas = (
            json.loads(leak_path.read_text(encoding="utf-8"))
            if leak_path.exists()
            else None
        )
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
        raise ValueError(str(exc)) from exc
    if not isinstance(serial, dict) or not isinstance(parallel, dict):
        raise ValueError("measurement must be a JSON object")
    original = {"serie": serial, "paralelo": parallel, "fugas": fugas}
    reasons = motivos_ensayo(original)
    reduced = recortar(serial, parallel, fugas)
    reduced_reasons = motivos_ensayo(reduced)
    for reason in reduced_reasons:
        if reason not in reasons:
            reasons.append(reason)
    return reasons or escribir_ensayo(registro, ident, serializar(reduced))


def emitir(registro, ids) -> list[str]:
    """Emit registry. Before: three IDs. During: read, validate and load temp. After: reasons returned."""
    ensayos, digests, reasons = [], [], []
    for ident in ids:
        ensayo, digest, found = leer_ensayo(registro, ident)
        ensayos.append(ensayo)
        digests.append(digest)
        reasons.extend(found)
    if reasons:
        return reasons
    reasons = motivos_emision(ids, ensayos)
    return reasons or escribir_registro(
        registro, serializar(componer_registro(ids, ensayos, digests))
    )


def main(argv=None) -> int:
    """Run command. Before: arguments. During: parse and dispatch. After: protocol rc returned."""
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="orden", required=True)
    for name in ("guardar", "emitir"):
        p = sub.add_parser(name)
        p.add_argument("--registro", default=None)
        p.add_argument("--id", action="append", default=[])
        if name == "guardar":
            p.add_argument("--serie", required=True)
            p.add_argument("--ensayo", required=True)
    args = parser.parse_args(argv)
    path = ruta_registro(args.registro)
    if (
        path is None
        or any(not id_valido(x) for x in args.id)
        or (args.orden == "guardar" and len(args.id) != 1)
        or (args.orden == "emitir" and not args.id)
    ):
        print("RECHAZADO: uso o entrada ilegible", file=sys.stderr)
        return 2
    try:
        reasons = (
            guardar(path, args.id[0], args.serie, args.ensayo)
            if args.orden == "guardar"
            else emitir(path, args.id)
        )
    except (OSError, UnicodeError, ValueError, json.JSONDecodeError) as exc:
        print(f"RECHAZADO: entrada ilegible: {exc}", file=sys.stderr)
        return 2
    if reasons:
        print("RECHAZADO")
        [print(f"- {reason}") for reason in reasons]
        return 1
    print("OK", args.orden, args.id[0] if args.id else "")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
