"""Before: specify the public measurement CLI with isolated JSONL fixtures.

During: exercise measurement, inventory, comparison, validation, and read-only
behaviour through ``main``.

After: every ticket invariant has an executable regression test without using
live transcript folders.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest
from scripts.flight.measure_tick_cost import METRICS, _inventory, main


def _write_jsonl(
    folder: Path, records: list[dict], name: str = "session.jsonl"
) -> Path:
    """Before: receive records for one synthetic transcript.

    During: serialize each record as one JSON line in the temporary folder.

    After: return the created transcript path.
    """
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_text(
        "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records),
        encoding="utf-8",
    )
    return path


def _usage(
    input_tokens: int, cache_read: int = 0, creation: int = 0, output: int = 1
) -> dict:
    """Before: receive explicit token components.

    During: build the transcript usage object used by Claude records.

    After: return a complete usage mapping.
    """
    return {
        "input_tokens": input_tokens,
        "cache_read_input_tokens": cache_read,
        "cache_creation_input_tokens": creation,
        "output_tokens": output,
    }


def _turn(
    co: int,
    usages: list[dict],
    model: str = "model-a",
    timestamp: str = "2026-01-01T00:00:00Z",
    tool: bool = False,
) -> list[dict]:
    """Before: receive a pulse definition.

    During: emit its opening user record, assistant records, and optional tool use.

    After: return valid records for one pulse.
    """
    records: list[dict] = [
        {
            "type": "user",
            "timestamp": timestamp,
            "message": {"content": f"LATIDO CO-{co}"},
        }
    ]
    if tool:
        records.append(
            {
                "type": "assistant",
                "timestamp": timestamp,
                "message": {
                    "model": model,
                    "content": [{"type": "tool_use", "name": "Read", "id": f"t{co}"}],
                    "usage": usages[0],
                },
            }
        )
        records.append(
            {
                "type": "user",
                "timestamp": timestamp,
                "message": {
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": f"t{co}",
                            "content": "salida",
                        }
                    ]
                },
            }
        )
        usages = usages[1:]
    records.extend(
        {
            "type": "assistant",
            "timestamp": timestamp,
            "message": {"model": model, "content": [], "usage": usage},
        }
        for usage in usages
    )
    return records


def _measure(tmp_path: Path, folders: list[Path], *extra: str) -> dict:
    """Before: receive fixture folders and CLI options.

    During: invoke the public measurement mode and load its JSON output.

    After: return the parsed measurement artifact.
    """
    out = tmp_path / "out.json"
    if out.exists():
        out.unlink()
    argv = [arg for folder in folders for arg in ("--project-dir", str(folder))]
    argv.extend(extra)
    argv.extend(("--out", str(out)))
    rc = main(argv)
    assert rc == 0
    return json.loads(out.read_text(encoding="utf-8"))


def test_mutation_m01_dos_carpetas_suma_8(tmp_path: Path) -> None:
    """Before: create five and three pulses plus non-pulse turns.

    During: measure both distinct folders.

    After: all eight pulses and their account breakdown are present.
    """
    first = tmp_path / "cuenta-a"
    second = tmp_path / "cuenta-b"
    first_records: list[dict] = []
    for i in range(1, 6):
        first_records.extend(_turn(i, [_usage(10, output=i)]))
    first_records.extend([{"type": "user", "message": {"content": "normal"}}] * 2)
    second_records: list[dict] = []
    for i in range(6, 9):
        second_records.extend(_turn(i, [_usage(10, output=i)]))
    second_records.extend([{"type": "user", "message": {"content": "normal"}}] * 2)
    _write_jsonl(first, first_records)
    _write_jsonl(second, second_records)
    result = _measure(tmp_path, [first, second])
    assert result["meta"]["n"] == 8
    assert {
        key: value["n"] for key, value in result["agregados"]["por_cuenta"].items()
    } == {"cuenta-a": 5, "cuenta-b": 3}


def test_mutation_m02_campos_exactos(tmp_path: Path) -> None:
    """Before: create a pulse with hand-calculated usage.

    During: measure it through the CLI.

    After: all six token and call fields equal their exact expected values.
    """
    folder = tmp_path / "cuenta"
    _write_jsonl(
        folder, _turn(7, [_usage(100, 20, 30, 9), _usage(130, 40, 10, 11)], tool=True)
    )
    pulse = _measure(tmp_path, [folder])["pulsos"][0]
    assert {
        key: pulse[key]
        for key in (
            "llamadas",
            "salida",
            "ctx0",
            "ctx1",
            "crecimiento",
            "fresco",
            "cache_read",
        )
    } == {
        "llamadas": 1,
        "salida": 20,
        "ctx0": 150,
        "ctx1": 180,
        "crecimiento": 30,
        "fresco": 270,
        "cache_read": 60,
    }


def test_mutation_m03_rango_y_desglose(tmp_path: Path) -> None:
    """Before: create three COs and two models.

    During: apply an inclusive CO range.

    After: only CO 2 and 3 remain and account/model groups sum to the total.
    """
    folder = tmp_path / "cuenta"
    records = (
        _turn(1, [_usage(1)], model="m1")
        + _turn(2, [_usage(2)], model="m1")
        + _turn(3, [_usage(3)], model="m2")
        + _turn(4, [_usage(4)], model="m2")
    )
    _write_jsonl(folder, records)
    result = _measure(tmp_path, [folder], "--co-from", "2", "--co-to", "3")
    assert [pulse["co"] for pulse in result["pulsos"]] == [2, 3]
    assert result["meta"]["n"] == 2
    assert (
        sum(group["n"] for group in result["agregados"]["por_cuenta_modelo"].values())
        == 2
    )


def test_mutation_m04_p90_n5(tmp_path: Path) -> None:
    """Before: create groups with two and six observations.

    During: measure all observations.

    After: small-group p90 is null and six-item p90 is the indexed value.
    """
    folder = tmp_path / "cuenta"
    records: list[dict] = []
    for i in range(2):
        records += _turn(i + 1, [_usage(10, cache_read=i + 1, output=1)], model="small")
    for i in range(6):
        records += _turn(
            i + 10, [_usage(10, cache_read=i + 1, output=1)], model="large"
        )
    _write_jsonl(folder, records)
    result = _measure(tmp_path, [folder])
    small = result["agregados"]["por_modelo"]["small"]
    large = result["agregados"]["por_modelo"]["large"]
    assert small["cache_read"]["p90"] is None
    assert large["cache_read"]["p90"] == 5
    assert large["cache_read"]["p90"] >= large["cache_read"]["mediana"]


def test_mutation_m05_sin_respuesta(tmp_path: Path) -> None:
    """Before: create two pulses without usage-bearing assistants.

    During: measure them.

    After: both count in the denominator and neither enters numeric aggregates.
    """
    folder = tmp_path / "cuenta"
    _write_jsonl(
        folder, _turn(1, [], model="<synthetic>") + _turn(2, [], model="<synthetic>")
    )
    result = _measure(tmp_path, [folder])
    assert result["meta"]["n"] == 2
    assert result["meta"]["n_sin_respuesta"] == 2
    assert result["agregados"]["global"]["cache_read"]["n"] == 0


def test_mutation_m06_inventario_clases(tmp_path: Path) -> None:
    """Before: create a known UTF-8 inventory fixture.

    During: run inventory mode.

    After: historical bytes, reference counts, unique references, and protocol occurrences match.
    """
    path = tmp_path / "latido.md"
    text = (
        "[HISTORICO]A\n[HISTORICO]B\n[HISTORICO]C\n"
        + " ".join(f"CO-{i} (mcp:{i:032x})" for i in [1, 2, 3, 4, 5, 6, 1, 2, 3, 4])
        + "\nPROTOCOLO_POSTCOMPACTACION_CO-1.md\n"
    )
    path.write_text(text, encoding="utf-8")
    out = tmp_path / "inventory.json"
    assert main(["--inventario", str(path), "--out", str(out)]) == 0
    result = json.loads(out.read_text(encoding="utf-8"))["inventario"]
    assert result["n_bloques_historico"] == 3
    assert result["por_clase"]["historico"]["bytes"] == len(
        b"[HISTORICO]A\n[HISTORICO]B\n[HISTORICO]C"
    )
    assert result["referencias"] == {"total": 10, "unicas": 6}
    assert result["por_clase"]["protocolo"]["ocurrencias"] == 1


def _comparison_file(path: Path, count: int, cache: int) -> None:
    """Before: receive a target artifact path and pulse count.

    During: write comparable synthetic pulse records for both states.

    After: the artifact is ready for comparator mode.
    """
    pulses = [
        {
            "co": i,
            "cuenta": "cuenta",
            "modelo": "m",
            "estado": state,
            "ctx0": 100000,
            "vueltas": 2 + cache,
            "cache_read": cache,
        }
        for state in ("activo", "reposo")
        for i in range(count)
    ]
    path.write_text(json.dumps({"pulsos": pulses}), encoding="utf-8")


def test_mutation_m07_comparador_30(tmp_path: Path) -> None:
    """Before: prepare 29-pair and 30-pair artifacts.

    During: compare both thresholds.

    After: 29 is insufficient without numbers and 30 reports differences per state.
    """
    for count, expected, has_numbers in [
        (29, "INSUFICIENTE", False),
        (30, "COMPARABLE", True),
    ]:
        current = tmp_path / f"v{count}.json"
        candidate = tmp_path / f"c{count}.json"
        out = tmp_path / f"o{count}.json"
        _comparison_file(current, count, 1)
        _comparison_file(candidate, count, 3)
        assert (
            main(["--comparar", str(current), str(candidate), "--out", str(out)]) == 0
        )
        comparison = json.loads(out.read_text(encoding="utf-8"))["comparacion"]
        assert comparison["veredicto"] == expected
        for state in ("activo", "reposo"):
            assert ("diff_cache_read" in comparison[state]) is has_numbers


def test_mutation_m08_solo_lectura(tmp_path: Path) -> None:
    """Before: hash a private input folder.

    During: run measurement with an output outside the folder.

    After: inputs are byte-identical and only the requested output is new.
    """
    folder = tmp_path / "entrada"
    source = _write_jsonl(folder, _turn(1, [_usage(2)]))
    before = hashlib.sha256(source.read_bytes()).hexdigest()
    existing = {item.relative_to(tmp_path) for item in tmp_path.rglob("*")}
    _measure(tmp_path, [folder])
    after = hashlib.sha256(source.read_bytes()).hexdigest()
    assert before == after
    assert {item.relative_to(tmp_path) for item in tmp_path.rglob("*")} - existing == {
        Path("out.json")
    }


def test_mutation_m11_fraccion_cache_read(tmp_path: Path) -> None:
    """Before: create three pulses and two non-pulse usage turns in one session.

    During: measure session cache attribution.

    After: pulse cache fraction is exact and the five-session threshold remains n/a.
    """
    folder = tmp_path / "cuenta"
    records: list[dict] = []
    for i in range(3):
        records += _turn(i + 1, [_usage(1, cache_read=10)])
    records += [
        {"type": "user", "message": {"content": "normal"}},
        {
            "type": "assistant",
            "message": {"model": "m", "usage": _usage(1, cache_read=20)},
        },
    ]
    _write_jsonl(folder, records)
    result = _measure(tmp_path, [folder])
    session = result["meta"]["sesiones"][0]
    assert session["cache_read_pulsos"] == 30
    assert session["cache_read_total"] == 50
    assert session["fraccion"] == pytest.approx(0.6)
    assert result["agregados"]["m11"]["mediana"] is None


def test_mutation_m12_bytes_utf8(tmp_path: Path) -> None:
    """Before: create accented tool output and an unmatched tool use.

    During: measure command output sizes.

    After: sizes are UTF-8 byte counts and missing results are null.
    """
    folder = tmp_path / "cuenta"
    opening = {
        "type": "user",
        "timestamp": "2026-01-01T00:00:00Z",
        "message": {"content": "LATIDO CO-1"},
    }
    assistant = {
        "type": "assistant",
        "message": {
            "model": "m",
            "content": [
                {"type": "tool_use", "name": "Read", "id": "a"},
                {"type": "tool_use", "name": "Read", "id": "b"},
            ],
            "usage": _usage(1),
        },
    }
    result = {
        "type": "user",
        "message": {
            "content": [
                {"type": "tool_result", "tool_use_id": "a", "content": "áé\nsegunda"}
            ]
        },
    }
    _write_jsonl(folder, [opening, assistant, result])
    orders = _measure(tmp_path, [folder])["pulsos"][0]["ordenes"]
    assert orders == [
        {
            "tool": "Read",
            "bytes_totales": len("áé\nsegunda".encode()),
            "bytes_primera_linea": len("áé".encode()),
        },
        {"tool": "Read", "bytes_totales": None, "bytes_primera_linea": None},
    ]


def test_estados_estampa_y_fail_closed(tmp_path: Path) -> None:
    """Before: create a timestamped pulse and state windows.

    During: validate accepted and malformed state files.

    After: timestamps map to states and every malformed file returns rc 2.
    """
    folder = tmp_path / "cuenta"
    _write_jsonl(folder, _turn(1, [_usage(1)], timestamp="2026-01-01T01:00:00Z"))
    states = tmp_path / "states.json"
    states.write_text(
        json.dumps(
            {
                "ventanas": [
                    {
                        "desde": "2026-01-01T00:00:00Z",
                        "hasta": "2026-01-01T02:00:00Z",
                        "estado": "activo",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    assert (
        _measure(tmp_path, [folder], "--estados", str(states))["pulsos"][0]["estado"]
        == "activo"
    )
    for value in [
        "{}",
        '{"ventanas":[{"desde":"bad","hasta":"2026-01-01T02:00:00Z","estado":"activo"}]}',
        '{"ventanas":[{"desde":"2026-01-01T02:00:00Z","hasta":"2026-01-01T01:00:00Z","estado":"reposo"}]}',
        '{"ventanas":[{"desde":"2026-01-01T00:00:00Z","hasta":"2026-01-01T02:00:00Z","estado":"other"}]}',
    ]:
        states.write_text(value, encoding="utf-8")
        assert (
            main(
                [
                    "--project-dir",
                    str(folder),
                    "--estados",
                    str(states),
                    "--out",
                    str(tmp_path / f"bad-{len(value)}.json"),
                ]
            )
            == 2
        )


def test_dedupe_y_carpetas_identicas(tmp_path: Path) -> None:
    """Before: prepare repeated, identical-content, and distinct paths.

    During: measure each topology.

    After: realpath duplicates are skipped and content duplicates are reported without merging.
    """
    first = tmp_path / "one"
    second = tmp_path / "two"
    _write_jsonl(first, _turn(1, [_usage(1)]))
    _write_jsonl(second, _turn(1, [_usage(1)]))
    duplicate = _measure(tmp_path, [first, first])
    assert duplicate["meta"]["n"] == 1
    assert duplicate["meta"]["cuenta"] == "n/a"
    assert any("duplicada de" in item for item in duplicate["meta"]["carpetas_leidas"])
    identical = _measure(tmp_path, [first, second])
    assert str(first) in identical["meta"]["carpetas_leidas"]
    assert str(second) in identical["meta"]["carpetas_leidas"]
    assert any(
        "identico contenido" in item for item in identical["meta"]["carpetas_leidas"]
    )
    assert identical["meta"]["cuenta"] == "n/a"
    assert identical["meta"]["cuenta_motivo"] == "cuenta no separable"
    third = tmp_path / "three"
    _write_jsonl(
        third,
        [*_turn(2, [_usage(2)]), {"type": "user", "message": {"content": "different"}}],
    )
    distinct = _measure(tmp_path, [first, third])
    assert distinct["meta"]["cuenta"] == "separable"


def test_compact_boundary_flag(tmp_path: Path) -> None:
    """Before: place a compact boundary inside a pulse.

    During: measure the pulse.

    After: the flag and counter are set while growth is null and other fields remain measured.
    """
    folder = tmp_path / "cuenta"
    records = _turn(1, [_usage(10, cache_read=2), _usage(20, cache_read=3)])
    records.insert(2, {"type": "system", "subtype": "compact_boundary"})
    _write_jsonl(folder, records)
    result = _measure(tmp_path, [folder])
    assert result["pulsos"][0]["compact_boundary"] is True
    assert result["pulsos"][0]["crecimiento"] is None
    assert result["pulsos"][0]["vueltas"] == 2
    assert result["meta"]["n_compactados"] == 1


def test_usage_fail_closed_y_cli(tmp_path: Path) -> None:
    """Before: prepare malformed usage and conflicting CLI modes.

    During: invoke invalid public CLI forms.

    After: each form fails closed with rc 2 and existing output is never overwritten.
    """
    folder = tmp_path / "cuenta"
    _write_jsonl(folder, _turn(1, [{"cache_read_input_tokens": 1, "output_tokens": 1}]))
    assert (
        main(["--project-dir", str(folder), "--out", str(tmp_path / "bad.json")]) == 2
    )
    assert main(["--project-dir", str(folder)]) == 2
    assert (
        main(
            [
                "--inventario",
                str(folder / "x"),
                "--comparar",
                "a",
                "b",
                "--out",
                str(tmp_path / "bad2.json"),
            ]
        )
        == 2
    )
    existing = tmp_path / "existing.json"
    existing.write_text("old", encoding="utf-8")
    assert main(["--project-dir", str(folder), "--out", str(existing)]) == 2


def test_dedupe_message_id_y_pulso_supervision(tmp_path: Path) -> None:
    """Before: repeat one assistant message and add a supervision heartbeat.

    During: measure both transcript shapes through the public CLI.

    After: the repeated message is counted once and the supervision heartbeat is measured.
    """
    folder = tmp_path / "cuenta"
    duplicate = _turn(176, [_usage(100, cache_read=80, creation=20)])
    duplicate.append(duplicate[-1].copy())
    duplicate[-1]["message"] = dict(duplicate[-1]["message"])
    duplicate[-1]["message"]["id"] = "message-1"
    duplicate[-2]["message"]["id"] = "message-1"
    _write_jsonl(folder, duplicate)
    duplicate_result = _measure(tmp_path, [folder])
    assert duplicate_result["pulsos"][0]["vueltas"] == 1
    assert duplicate_result["pulsos"][0]["cache_read"] == 80

    supervision = tmp_path / "supervision"
    _write_jsonl(supervision, _turn(175, [_usage(100, cache_read=80)]))
    records = json.loads(
        "["
        + ",".join(supervision.joinpath("session.jsonl").read_text().splitlines())
        + "]"
    )
    records[0]["message"]["content"] = "LATIDO SUPERVISION CO-175"
    _write_jsonl(supervision, records)
    supervision_result = _measure(tmp_path, [supervision])
    assert supervision_result["meta"]["n"] == 1
    assert supervision_result["pulsos"][0]["co"] == 175

    unrelated = tmp_path / "unrelated"
    _write_jsonl(unrelated, _turn(999, [_usage(10)]))
    unrelated_records = json.loads(
        "["
        + ",".join(unrelated.joinpath("session.jsonl").read_text().splitlines())
        + "]"
    )
    unrelated_records[0]["message"]["content"] = "LATIDO AJENO CO-999"
    _write_jsonl(unrelated, unrelated_records)
    assert _measure(tmp_path, [unrelated])["meta"]["n"] == 0


def test_dedupe_apertura_no_crea_pulso_fantasma(tmp_path: Path) -> None:
    """Before: repeat a heartbeat opening with the same message id.

    During: measure the transcript through the public CLI.

    After: the repeated opening contributes one pulse and one response only.
    """
    folder = tmp_path / "cuenta"
    records = _turn(176, [_usage(100, cache_read=80)])
    records[0]["message"]["id"] = "opening-1"
    repeated_opening = json.loads(json.dumps(records[0]))
    records.insert(1, repeated_opening)
    _write_jsonl(folder, records)
    result = _measure(tmp_path, [folder])
    assert result["meta"]["n"] == 1
    assert result["meta"]["n_sin_respuesta"] == 0
    assert result["pulsos"][0]["vueltas"] == 1


def test_pulso_sin_respuesta_es_despierta(tmp_path: Path) -> None:
    """Before: create a heartbeat opening without a usage-bearing response.

    During: measure the pulse through the public CLI.

    After: it remains in the denominator and is explicitly classified as awake.
    """
    folder = tmp_path / "cuenta"
    _write_jsonl(folder, _turn(176, [], model="<synthetic>"))
    result = _measure(tmp_path, [folder])
    assert result["meta"]["n"] == 1
    assert result["meta"]["n_sin_respuesta"] == 1
    assert result["pulsos"][0]["estado_tick"] == "despierta"


def test_pesos_por_defecto_quedan_declarados(tmp_path: Path) -> None:
    """Before: create one pulse without overriding pricing parameters.

    During: measure it through the public CLI using parser defaults.

    After: the artifact exposes the declared default weights and cost.
    """
    folder = tmp_path / "cuenta"
    _write_jsonl(folder, _turn(176, [_usage(100, cache_read=80, creation=20)]))
    result = _measure(tmp_path, [folder])
    assert result["meta"]["pesos_coste"] == {"cache_read": 0.1, "fresco": 1.0}
    assert result["pulsos"][0]["coste_ponderado"] == pytest.approx(128)


def test_coste_ponderado_usa_pesos_declarados(tmp_path: Path) -> None:
    """Before: create one pulse with fresh and cache-read tokens.

    During: measure it once with unit weights and once with declared prices.

    After: unit weights equal the raw sum and non-unit weights change the result.
    """
    folder = tmp_path / "cuenta"
    _write_jsonl(folder, _turn(176, [_usage(100, cache_read=80, creation=20)]))
    unit = _measure(
        tmp_path,
        [folder],
        "--peso-cache-read",
        "1",
        "--peso-fresco",
        "1",
    )
    priced = _measure(
        tmp_path,
        [folder],
        "--peso-cache-read",
        "0.1",
        "--peso-fresco",
        "2",
    )
    assert unit["pulsos"][0]["coste_ponderado"] == 200
    assert priced["pulsos"][0]["coste_ponderado"] == pytest.approx(248)
    assert priced["meta"]["pesos_coste"] == {
        "cache_read": 0.1,
        "fresco": 2.0,
    }


def test_informe_cache_fria_separa_tiempo_y_compactacion(tmp_path: Path) -> None:
    """Before: create a cold pulse after a compacted earlier pulse.

    During: measure with an explicit fresh-token threshold.

    After: only the cold pulse is reported with elapsed seconds and prior compaction.
    """
    folder = tmp_path / "cuenta"
    first = _turn(
        176,
        [_usage(10, cache_read=2), _usage(20, cache_read=3)],
        timestamp="2026-01-01T00:00:00Z",
    )
    first.insert(2, {"type": "system", "subtype": "compact_boundary"})
    second = _turn(
        176,
        [_usage(100, cache_read=8, creation=200)],
        timestamp="2026-01-01T00:02:00Z",
    )
    _write_jsonl(folder, first + second)
    result = _measure(tmp_path, [folder], "--cache-fria-umbral", "100")
    report = result["cache_fria"]
    assert report["umbral_fresco_tokens"] == 100
    assert [item["fresco"] for item in report["pulsos"]] == [300]
    assert report["pulsos"][0]["segundos_desde_pulso_anterior"] == 120
    assert report["pulsos"][0]["segundos_desde_llamada_anterior"] == 120
    assert report["pulsos"][0]["compactacion_previa"] is True


def test_cache_fria_separa_llamada_de_pulso_anterior(tmp_path: Path) -> None:
    """Before: place a non-heartbeat assistant call between two heartbeats.

    During: measure the cold-cache report through the public CLI.

    After: call elapsed time uses the latest prior usage, while pulse elapsed
    time still uses the previous heartbeat; the first pulse has no prior call.
    """
    folder = tmp_path / "cuenta"
    first = _turn(
        176,
        [_usage(10, cache_read=2)],
        timestamp="2026-01-01T00:00:00Z",
    )
    interstitial = [
        {
            "type": "user",
            "timestamp": "2026-01-01T00:01:00Z",
            "message": {"content": "consulta intermedia"},
        },
        {
            "type": "assistant",
            "timestamp": "2026-01-01T00:01:00Z",
            "message": {
                "model": "model-a",
                "content": [],
                "usage": _usage(10, cache_read=2),
            },
        },
    ]
    second = _turn(
        176,
        [_usage(100, cache_read=8, creation=200)],
        timestamp="2026-01-01T00:02:00Z",
    )
    _write_jsonl(folder, first + interstitial + second)
    result = _measure(tmp_path, [folder], "--cache-fria-umbral", "100")
    assert result["pulsos"][0]["segundos_desde_llamada_anterior"] is None
    cold = result["cache_fria"]["pulsos"][0]
    assert cold["segundos_desde_pulso_anterior"] == 120
    assert cold["segundos_desde_llamada_anterior"] == 60


def test_m06_inventory_counts_launch_and_lowercase_legacy_ids(tmp_path: Path) -> None:
    """Before: create references using launch, lowercase legacy, and uppercase ids.

    During: inventory the heartbeat references through the production helper.

    After: launch and lowercase legacy references count, while uppercase does not.
    """
    launch = "mcp:launch:" + "a" * 64
    text = f"CO-1 ({launch})\nCO-2 (mcp:a1b2-c3)\nCO-3 (mcp:ABCDEF12)\n"
    path = tmp_path / "latido.md"
    path.write_text(text, encoding="utf-8")

    inventory = _inventory(path)

    assert inventory["referencias"] == {"total": 2, "unicas": 2}


# --- WOT-2026-259c: dimensiones declaradas -----------------------------------


def _session_259c(
    folder: Path,
    session_id: str,
    *,
    co: int = 1,
    model: str = "claude-opus-5-6",
    cwd: str = "/work/orquestadora-1",
    usage: dict | None = None,
) -> Path:
    """Before: receive the identity, worktree, model, and usage of one session.

    During: write one pulse with the real per-record sessionId and cwd.

    After: return the created transcript path.
    """
    records = _turn(co, [usage or _usage(100)], model=model)
    for record in records:
        record["sessionId"] = session_id
        record["cwd"] = cwd
    return _write_jsonl(folder, records, name=f"{session_id}.jsonl")


def _manifest_259c(path: Path, entregas: list[dict]) -> Path:
    """Before: receive declared deliveries.

    During: write them as the JSON manifest.

    After: return the manifest path.
    """
    path.write_text(json.dumps({"entregas": entregas}), encoding="utf-8")
    return path


def test_259c_d01_sin_opciones_las_claves_son_las_de_siempre(tmp_path: Path) -> None:
    """Before: measure a transcript that carries cwd and sessionId.

    During: run without any of the new options.

    After: every legacy key is present, in order, and no optional one appears.
    """
    folder = tmp_path / "cuenta"
    _session_259c(folder, "s1")
    result = _measure(tmp_path, [folder])

    assert list(result) == ["meta", "pulsos", "agregados", "cache_fria"]
    legacy_meta = [
        "carpetas_leidas",
        "rango_co",
        "modelos",
        "n",
        "n_sin_respuesta",
        "n_compactados",
        "cuenta",
        "sesiones",
        "pesos_coste",
    ]
    assert [key for key in result["meta"] if key in legacy_meta] == legacy_meta
    assert list(result["agregados"]) == [
        "global",
        "por_co",
        "por_cuenta",
        "por_modelo",
        "por_cuenta_modelo",
        "m11",
    ]
    assert list(result["pulsos"][0]) == [
        "co",
        "cuenta",
        "modelo",
        "llamadas",
        "vueltas",
        "salida",
        "ctx0",
        "ctx1",
        "crecimiento",
        "fresco",
        "cache_read",
        "coste_ponderado",
        "timestamp",
        "estado",
        "compact_boundary",
        "estado_tick",
        "ordenes",
        "segundos_desde_pulso_anterior",
        "segundos_desde_llamada_anterior",
        "compactacion_previa",
    ]


def test_259c_s2_filtra_por_el_worktree_declarado(tmp_path: Path) -> None:
    """Before: two sessions launched from sibling worktrees.

    During: measure with one of them declared, using another separator style.

    After: pulses and session accounting cover only that worktree.
    """
    folder = tmp_path / "cuenta"
    inside = _session_259c(folder, "s1", co=1, cwd="C:\\Work\\wt\\orquestadora-1")
    _session_259c(folder, "s2", co=2, cwd="C:\\Work\\wt\\orquestadora-10")

    result = _measure(tmp_path, [folder], "--worktree", "c:/work/wt/orquestadora-1/")

    assert [pulse["co"] for pulse in result["pulsos"]] == [1]
    assert result["meta"]["n"] == 1
    assert [item["fichero"] for item in result["meta"]["sesiones"]] == [str(inside)]


def test_259c_d04_agrupa_por_entrega_cerrada_declarada(tmp_path: Path) -> None:
    """Before: two sessions of closed deliveries and one of an open delivery.

    During: measure with the manifest.

    After: only the closed deliveries form groups; the global universe is whole.
    """
    folder = tmp_path / "cuenta"
    for co, session_id in enumerate(("s1", "s2", "s3"), 1):
        _session_259c(folder, session_id, co=co)
    manifest = _manifest_259c(
        tmp_path / "entregas.json",
        [
            {"id": "E-1", "estado": "cerrada", "sesiones": [{"id": "s1"}]},
            {"id": "E-2", "estado": "cerrada", "sesiones": [{"id": "s2"}]},
            {"id": "E-3", "estado": "abierta", "sesiones": [{"id": "s3"}]},
        ],
    )

    result = _measure(tmp_path, [folder], "--entregas", str(manifest))

    groups = result["agregados"]["por_entrega"]
    assert {
        key: (value["n"], value["alcance"]["co"]) for key, value in groups.items()
    } == {"E-1": (1, [1]), "E-2": (1, [2])}
    assert result["agregados"]["global"]["n"] == 3


def test_259c_d05_las_fases_del_im_son_una_dimension(tmp_path: Path) -> None:
    """Before: sessions declared in two different IM phases.

    During: measure with the manifest.

    After: each phase keeps its own group and consumption.
    """
    folder = tmp_path / "cuenta"
    _session_259c(folder, "s1", co=1, usage=_usage(100))
    _session_259c(folder, "s2", co=2, usage=_usage(700))
    manifest = _manifest_259c(
        tmp_path / "entregas.json",
        [
            {
                "id": "E-1",
                "estado": "abierta",
                "sesiones": [{"id": "s1", "fase": "A"}, {"id": "s2", "fase": "C"}],
            }
        ],
    )

    result = _measure(tmp_path, [folder], "--entregas", str(manifest))

    groups = result["agregados"]["por_fase_im"]
    assert {key: value["fresco"]["mediana"] for key, value in groups.items()} == {
        "A": 100,
        "C": 700,
    }


def test_259c_d06_nan_y_codex_separados(tmp_path: Path) -> None:
    """Before: one NaN pulse and one Codex pulse in the same account.

    During: ask for the backend split.

    After: two backend groups carry their own consumption.
    """
    folder = tmp_path / "cuenta"
    _session_259c(
        folder, "s1", co=1, model="nan/qwen4-35b-a3b", usage=_usage(100, output=3)
    )
    _session_259c(folder, "s2", co=2, model="gpt-5.6-luna", usage=_usage(700, output=9))

    result = _measure(tmp_path, [folder], "--por-backend")

    groups = result["agregados"]["por_backend"]
    assert {
        key: (value["fresco"]["mediana"], value["salida"]["mediana"])
        for key, value in groups.items()
    } == {"codex": (700, 9), "nan": (100, 3)}


def test_259c_d07_metrics_y_pesos_se_conservan(tmp_path: Path) -> None:
    """Before: one pulse with fresh, creation, and cache-read tokens.

    During: measure it with every new option active and default weights.

    After: metrics, weights, and weighted cost are the previous ones.
    """
    folder = tmp_path / "cuenta"
    _session_259c(folder, "s1", usage=_usage(100, cache_read=80, creation=20))
    manifest = _manifest_259c(
        tmp_path / "entregas.json",
        [{"id": "E-1", "estado": "cerrada", "sesiones": [{"id": "s1"}]}],
    )

    result = _measure(
        tmp_path,
        [folder],
        "--entregas",
        str(manifest),
        "--por-backend",
        "--worktree",
        "/work/orquestadora-1",
    )

    assert METRICS == (
        "llamadas",
        "vueltas",
        "salida",
        "ctx0",
        "ctx1",
        "crecimiento",
        "fresco",
        "cache_read",
    )
    assert result["meta"]["pesos_coste"] == {"cache_read": 0.1, "fresco": 1.0}
    assert result["pulsos"][0]["coste_ponderado"] == pytest.approx(128)
    group = result["agregados"]["por_entrega"]["E-1"]
    assert list(group) == ["n", "alcance", *METRICS]


def test_259c_d08_entradas_intactas_y_salida_estable(tmp_path: Path) -> None:
    """Before: hash a transcript and a manifest.

    During: measure twice with every new option.

    After: both outputs are identical and both inputs are byte-identical.
    """
    folder = tmp_path / "entrada"
    source = _session_259c(folder, "s1")
    manifest = _manifest_259c(
        tmp_path / "entregas.json",
        [{"id": "E-1", "estado": "cerrada", "sesiones": [{"id": "s1", "fase": "A"}]}],
    )
    before = [hashlib.sha256(p.read_bytes()).hexdigest() for p in (source, manifest)]
    outputs = []
    for name in ("uno.json", "dos.json"):
        out = tmp_path / name
        argv = [
            "--project-dir",
            str(folder),
            "--entregas",
            str(manifest),
            "--worktree",
            "/work/orquestadora-1",
            "--por-backend",
            "--out",
            str(out),
        ]
        assert main(argv) == 0
        outputs.append(out.read_bytes())

    assert outputs[0] == outputs[1]
    after = [hashlib.sha256(p.read_bytes()).hexdigest() for p in (source, manifest)]
    assert after == before


def test_259c_d09_rc0_valido_y_rc2_invalido(tmp_path: Path) -> None:
    """Before: a valid transcript plus invalid declarations.

    During: invoke the public CLI with each of them.

    After: valid input returns 0; each invalid one returns 2 and writes nothing.
    """
    folder = tmp_path / "cuenta"
    _session_259c(folder, "s1")
    valid = _manifest_259c(tmp_path / "ok.json", [])
    broken = tmp_path / "roto.json"
    broken.write_text("{", encoding="utf-8")
    measure = ["--project-dir", str(folder)]

    assert (
        main([*measure, "--entregas", str(valid), "--out", str(tmp_path / "v.json")])
        == 0
    )
    invalid = [
        [*measure, "--entregas", str(broken)],
        [*measure, "--entregas", str(tmp_path / "no-existe.json")],
        [*measure, "--worktree", "relativo/orquestadora-1"],
        ["--inventario", str(valid), "--por-backend"],
        ["--comparar", "a", "b", "--worktree", "/work/orquestadora-1"],
    ]
    for index, argv in enumerate(invalid):
        out = tmp_path / f"mal-{index}.json"
        assert main([*argv, "--out", str(out)]) == 2, argv
        assert not out.exists()


def test_259c_d10_no_hay_modulo_de_medicion_nuevo() -> None:
    """Before: the flight scripts of this repository.

    During: take the census of measurement modules and of sibling modules that
    the two meters load by path.

    After: no new meter module exists and the meters only share each other.
    """
    flight = Path(__file__).resolve().parents[2] / "scripts" / "flight"
    assert sorted(path.name for path in flight.glob("measure_*.py")) == [
        "measure_retention_inventory.py",
        "measure_startup_context.py",
        "measure_tick_cost.py",
    ]
    loaded = {
        name: set(
            re.findall(
                r'with_name\("([^"]+)"\)',
                (flight / name).read_text(encoding="utf-8"),
            )
        )
        for name in ("measure_startup_context.py", "measure_tick_cost.py")
    }
    assert loaded == {
        "measure_startup_context.py": set(),
        "measure_tick_cost.py": {"thread_id.py", "measure_startup_context.py"},
    }


# --- WOT-2026-236c: latidos de tarea programada y todas sus herramientas ------

T3_236C = (
    '[T3 Code: scheduled task "s" sent this prompt, not the user typing in this chat.]'
)
FILLER_236C = "x" * 700
STAMP_236C = "2026-01-01T00:00:00Z"


def _opening_236c(content: str | list) -> dict:
    """Before: receive the content of an opening, as text or as blocks.

    During: wrap it in the real shape of a user record.

    After: return the opening record.
    """
    return {
        "type": "user",
        "timestamp": STAMP_236C,
        "message": {"role": "user", "content": content},
    }


def _tool_236c(tool_id: str | None = None, name: str = "Bash") -> dict:
    """Before: receive an optional block id and the tool name.

    During: build a tool_use block, leaving the id out when there is none.

    After: return the block.
    """
    block = {"type": "tool_use", "name": name, "input": {}}
    if tool_id is not None:
        block["id"] = tool_id
    return block


def _reply_236c(message_id: str, *blocks: dict) -> list[dict]:
    """Before: receive one response id and its content blocks.

    During: store one block per record, all with the same message.id and usage,
    as real transcripts do.

    After: return the assistant records.
    """
    return [
        {
            "type": "assistant",
            "timestamp": STAMP_236C,
            "message": {
                "id": message_id,
                "model": "modelo-x",
                "content": [block],
                "usage": _usage(1, cache_read=80, creation=2, output=5),
            },
        }
        for block in blocks
    ]


def _result_236c(tool_id: str, content: str = "salida") -> dict:
    """Before: receive a tool id and its output.

    During: build the user record that returns it.

    After: return the tool result record.
    """
    return {
        "type": "user",
        "timestamp": STAMP_236C,
        "message": {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": tool_id, "content": content}
            ],
        },
    }


def _beat_236c(number: int, content: str | list) -> list[dict]:
    """Before: receive a unique number and an opening content.

    During: follow the opening with one response spread over three records and
    the results of its two tools.

    After: return the records of one turn.
    """
    first, second = f"tu_{number}a", f"tu_{number}b"
    return [
        _opening_236c(content),
        *_reply_236c(
            f"msg_{number}",
            {"type": "text", "text": "mido"},
            _tool_236c(first),
            _tool_236c(second),
        ),
        _result_236c(first),
        _result_236c(second),
    ]


def _spread_reply_236c() -> list[dict]:
    """Before: no inputs.

    During: spread one response over four records (text, tu_1, tu_2 and tu_1
    again) and add the two results.

    After: return response A of the ticket.
    """
    return [
        *_reply_236c(
            "msg_A",
            {"type": "text", "text": "mido"},
            _tool_236c("tu_1"),
            _tool_236c("tu_2", name="Read"),
            _tool_236c("tu_1"),
        ),
        _result_236c("tu_1", "áé\nsegunda"),
        _result_236c("tu_2"),
    ]


def _measure_openings_236c(
    tmp_path: Path, contents: list[str | list], *extra: str
) -> dict:
    """Before: receive opening contents and CLI options.

    During: write one answered turn per content into one transcript and measure.

    After: return the parsed measurement artifact.
    """
    folder = tmp_path / "cuenta"
    records: list[dict] = []
    for number, content in enumerate(contents):
        records += _beat_236c(number, content)
    _write_jsonl(folder, records)
    return _measure(tmp_path, [folder], *extra)


def test_236c_d01_las_tres_senales_hacen_un_pulso(tmp_path: Path) -> None:
    """Before: scheduled tasks carrying each signal, as text and as blocks.

    During: measure them.

    After: every one is a pulse of its own CO.
    """
    blocks = [
        {"type": "text", "text": T3_236C},
        {"type": "text", "text": "Eres CO-10. Toca"},
        {"type": "image", "source": {"type": "base64", "data": ""}},
        {"type": "text", "text": "latido."},
    ]

    result = _measure_openings_236c(
        tmp_path,
        [
            f"{T3_236C}\n\nSigue ENTERO C:/x/LATIDO_CO-7_v1.md",
            f"  {T3_236C}\n\n   latido de control de CO-8",
            f"{T3_236C}\nEres CO-9, coordinadora. LATIDO de relevo.",
            blocks,
            f"{T3_236C}\nAviso. {FILLER_236C} LATIDO_CO-11",
        ],
    )

    assert [pulse["co"] for pulse in result["pulsos"]] == [7, 8, 9, 10, 11]
    assert result["meta"]["n"] == 5


def test_236c_d02_lo_que_no_es_latido_no_se_mide(tmp_path: Path) -> None:
    """Before: six scheduled tasks that only look like heartbeats, and one
    message from another agent.

    During: measure them.

    After: there is no pulse; the six tasks are counted and none is a heartbeat.
    """
    result = _measure_openings_236c(
        tmp_path,
        [
            f"{T3_236C}\nRevisa la cola.",
            f"{T3_236C}\nAviso de retorno de cuenta (CO-7): el latido sigue igual.",
            f"{T3_236C}\nLatidos: resumen de CO-7.",
            f"{T3_236C}\nEres CO-7, revisa los latidos.",
            f"{T3_236C}\nEres CO-7. {FILLER_236C} latido",
            T3_236C,
            '[T3 Code: the agent in T3 thread "x" sent this message, not the user.]'
            "\n\nSigue ENTERO LATIDO_CO-7_v1.md",
        ],
    )

    assert result["pulsos"] == []
    assert result["meta"]["n"] == 0
    assert result["meta"]["n_tareas_programadas"] == 6
    assert result["meta"]["n_latidos_programados"] == 0


def test_236c_d04_la_co_se_atribuye_por_orden(tmp_path: Path) -> None:
    """Before: heartbeats whose signals name different COs.

    During: measure them.

    After: "Eres" wins over the file, the file over a mention, and the first
    mention over a later one.
    """
    result = _measure_openings_236c(
        tmp_path,
        [
            f"{T3_236C}\nEres CO-7, supervisora. LATIDO: sigue ENTERO "
            "C:/x/LATIDO_CO-9_v1.md",
            f"{T3_236C}\nLatido de vigilancia de CO-8. Sigue ENTERO "
            "C:/x/LATIDO_CO-9_v1.md",
            f"{T3_236C}\nLatido de CO-8, releva a CO-9.",
        ],
    )

    assert [pulse["co"] for pulse in result["pulsos"]] == [7, 9, 8]


def test_236c_d05_un_latido_sin_numero_se_cuenta(tmp_path: Path) -> None:
    """Before: one heartbeat that names no CO.

    During: measure it without filters and with a CO range.

    After: it is no pulse in either case, it is counted, and rc stays 0.
    """
    content = f"{T3_236C}\n\nlatido de vigilancia sin numero."
    for extra in ((), ("--co-from", "1", "--co-to", "9")):
        result = _measure_openings_236c(tmp_path, [content], *extra)

        assert result["pulsos"] == []
        assert result["meta"]["n"] == 0
        assert result["meta"]["n_latidos_programados"] == 1
        assert result["meta"]["n_latidos_sin_co"] == 1


def test_236c_d06_todas_las_herramientas_y_los_tokens_una_vez(
    tmp_path: Path,
) -> None:
    """Before: a response spread over records that repeats one tool id, two
    equal tools without id, and a later pulse reusing an earlier id.

    During: measure them.

    After: tools are unique by id inside each pulse and usage is counted once.
    """
    folder = tmp_path / "cuenta"
    _write_jsonl(
        folder,
        [
            _opening_236c(f"{T3_236C}\nSigue ENTERO C:/x/LATIDO_CO-7_v1.md"),
            *_spread_reply_236c(),
            _opening_236c(f"{T3_236C}\nSigue ENTERO C:/x/LATIDO_CO-8_v1.md"),
            *_reply_236c("msg_B", _tool_236c(), _tool_236c()),
            _opening_236c(f"{T3_236C}\nSigue ENTERO C:/x/LATIDO_CO-9_v1.md"),
            *_reply_236c("msg_C", _tool_236c("tu_1")),
        ],
    )

    first, second, third = _measure(tmp_path, [folder])["pulsos"]

    assert first["llamadas"] == 2
    assert first["ordenes"] == [
        {
            "tool": "Bash",
            "bytes_totales": len("áé\nsegunda".encode()),
            "bytes_primera_linea": len("áé".encode()),
        },
        {"tool": "Read", "bytes_totales": 6, "bytes_primera_linea": 6},
    ]
    assert (first["vueltas"], first["cache_read"]) == (1, 80)
    assert second["llamadas"] == 2
    assert third["llamadas"] == 1


def test_236c_d07_la_regla_de_estado_tick_no_cambia(tmp_path: Path) -> None:
    """Before: pulses with two tools, one tool, none, and no response.

    During: measure them.

    After: the states are activo, quieto, quieto and despierta.
    """
    folder = tmp_path / "cuenta"
    opening = f"{T3_236C}\nSigue ENTERO C:/x/LATIDO_CO-7_v1.md"
    _write_jsonl(
        folder,
        [
            _opening_236c(opening),
            *_spread_reply_236c(),
            _opening_236c(opening),
            *_reply_236c(
                "msg_one", {"type": "text", "text": "mido"}, _tool_236c("tu_3")
            ),
            _result_236c("tu_3"),
            _opening_236c(opening),
            *_reply_236c("msg_none", {"type": "text", "text": "sin cambios"}),
            _opening_236c(opening),
        ],
    )

    pulses = _measure(tmp_path, [folder])["pulsos"]

    assert [pulse["estado_tick"] for pulse in pulses] == [
        "activo",
        "quieto",
        "quieto",
        "despierta",
    ]


def test_236c_d08_cero_latidos_avisa_sin_cambiar_el_rc(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Before: a folder without heartbeats and a folder with one.

    During: measure each one capturing stderr.

    After: only the first warns, naming the three counts; both return 0.
    """
    silent = tmp_path / "sin"
    _write_jsonl(
        silent,
        [
            _opening_236c(f"{T3_236C}\nRevisa la cola."),
            _opening_236c(f"{T3_236C}\nRevisa el reloj."),
        ],
    )
    _measure(tmp_path, [silent])
    warning = capsys.readouterr().err

    assert "n_tareas_programadas=2" in warning
    assert "n_latidos_programados=0" in warning
    assert "n_latidos_sin_co=0" in warning

    beating = tmp_path / "con"
    _write_jsonl(beating, _beat_236c(0, f"{T3_236C}\nLatido de CO-8."))
    _measure(tmp_path, [beating])

    assert capsys.readouterr().err == ""


def test_236c_d09_el_json_solo_gana_tres_claves_de_meta(tmp_path: Path) -> None:
    """Before: one heartbeat.

    During: measure it without options.

    After: the key sets are the previous ones plus the three new meta counts.
    """
    result = _measure_openings_236c(tmp_path, [f"{T3_236C}\nLatido de CO-8."])

    assert set(result) == {"meta", "pulsos", "agregados", "cache_fria"}
    assert set(result["meta"]) == {
        "carpetas_leidas",
        "rango_co",
        "modelos",
        "n",
        "n_sin_respuesta",
        "n_compactados",
        "cuenta",
        "sesiones",
        "pesos_coste",
        "n_tareas_programadas",
        "n_latidos_programados",
        "n_latidos_sin_co",
    }
    assert set(result["pulsos"][0]) == {
        "co",
        "cuenta",
        "modelo",
        "llamadas",
        "vueltas",
        "salida",
        "ctx0",
        "ctx1",
        "crecimiento",
        "fresco",
        "cache_read",
        "coste_ponderado",
        "timestamp",
        "estado",
        "compact_boundary",
        "estado_tick",
        "ordenes",
        "segundos_desde_pulso_anterior",
        "segundos_desde_llamada_anterior",
        "compactacion_previa",
    }


def test_236c_d05_una_mencion_fuera_de_la_ventana_no_atribuye(
    tmp_path: Path,
) -> None:
    """Before: a heartbeat whose only CO mention lies beyond 600 characters.

    During: measure it.

    After: it is no pulse and it is counted as a heartbeat without CO.
    """
    result = _measure_openings_236c(
        tmp_path,
        [f"{T3_236C}\nlatido de vigilancia. {FILLER_236C} releva a CO-9."],
    )

    assert result["pulsos"] == []
    assert result["meta"]["n_latidos_programados"] == 1
    assert result["meta"]["n_latidos_sin_co"] == 1


def test_236c_d04_eres_co_solo_vale_al_principio_del_cuerpo(tmp_path: Path) -> None:
    """Before: two tasks with "Eres CO-n" in the middle of the body.

    During: measure them.

    After: it neither makes a heartbeat nor attributes one.
    """
    result = _measure_openings_236c(
        tmp_path,
        [
            f"{T3_236C}\nAviso. Eres CO-7 y el latido sigue.",
            f"{T3_236C}\nLatido de CO-8. Eres CO-7.",
        ],
    )

    assert [pulse["co"] for pulse in result["pulsos"]] == [8]
    assert result["meta"]["n_tareas_programadas"] == 2
    assert result["meta"]["n_latidos_programados"] == 1


def test_236c_d05_un_latido_sin_numero_cierra_el_pulso_anterior(
    tmp_path: Path,
) -> None:
    """Before: a numbered heartbeat followed by one without number, each with
    its own response and tools.

    During: measure them.

    After: the pulse keeps only its own response and tools.
    """
    result = _measure_openings_236c(
        tmp_path,
        [
            f"{T3_236C}\nLatido de CO-7.",
            f"{T3_236C}\nlatido de vigilancia sin numero.",
        ],
    )

    [pulse] = result["pulsos"]
    assert pulse["co"] == 7
    assert (pulse["llamadas"], len(pulse["ordenes"])) == (2, 2)
    assert (pulse["vueltas"], pulse["cache_read"]) == (1, 80)
    assert result["meta"]["n_latidos_sin_co"] == 1


def test_236c_d02_la_ventana_acaba_en_el_caracter_600(tmp_path: Path) -> None:
    """Before: the word "latido" ending at body character 600 and at 601.

    During: measure both.

    After: only the one ending at 600 is a heartbeat.
    """
    bodies = []
    for head, end in (("Eres CO-7. ", 600), ("Eres CO-8. ", 601)):
        body = head + "x" * (end - len(head) - len(" latido")) + " latido"
        assert len(body) == end
        bodies.append(f"{T3_236C}\n{body}")

    result = _measure_openings_236c(tmp_path, bodies)

    assert [pulse["co"] for pulse in result["pulsos"]] == [7]
    assert result["meta"]["n_tareas_programadas"] == 2
    assert result["meta"]["n_latidos_programados"] == 1


def test_236c_d01_la_s2_no_distingue_mayusculas(tmp_path: Path) -> None:
    """Before: a task starting with "LATIDO " and carrying no other signal.

    During: measure it.

    After: it is a pulse of the mentioned CO.
    """
    result = _measure_openings_236c(
        tmp_path, [f"{T3_236C}\nLATIDO de vigilancia de CO-8."]
    )

    assert [pulse["co"] for pulse in result["pulsos"]] == [8]
