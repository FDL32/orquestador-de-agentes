"""Pruebas hermeticas del comprobador de celdas WOT-2026-161l."""

import hashlib
import importlib.util
import json
import os
import re
import sqlite3
import sys
from datetime import date
from pathlib import Path

import pytest
from scripts.flight import check_cell_conformance as checker


def _session(
    code,
    role="implantacion",
    status="ACTIVA",
    started="2026-11-10T10:00:00+01:00",
    **extra,
):
    value = {
        "code": code,
        "role": role,
        "status": status,
        "started": started,
        "threadId": f"mcp:{code}",
    }
    value.update(extra)
    return value


def _cell(builder="thread:delegated-task:one"):
    return {
        "revisor": "claude-sonnet-5",
        "builder": {"name": "codex gpt-5.6-luna", "threadId": builder},
        "lentes": ["glm5.3-flash", "deepseek-v4-flash"],
        "nivel": "medio",
        "esfuerzo": "alto",
        "cuenta": {"preferente": "alvarovans", "refugio": "brabander"},
        "fase": ["A", "B", "C", "D"],
    }


def _write_registry(path, sessions):
    path.write_text(json.dumps({"sessions": sessions}) + "\n", encoding="utf-8")


def _write_store(path, rows):
    connection = sqlite3.connect(path)
    connection.execute(
        "CREATE TABLE IF NOT EXISTS orchestration_v2_projection_threads ("
        "thread_id TEXT PRIMARY KEY, deleted_at TEXT, payload_json TEXT, "
        "provider_instance_id TEXT)"
    )
    for row in rows:
        connection.execute(
            "INSERT INTO orchestration_v2_projection_threads "
            "(thread_id, deleted_at, payload_json, provider_instance_id) VALUES (?,?,?,?)",
            (
                row["thread_id"],
                row.get("deleted_at"),
                json.dumps(row.get("payload", {})),
                row.get("account"),
            ),
        )
    connection.commit()
    connection.close()


def _run(registry, store, *flags):
    return checker.main(["--registry", str(registry), "--store", str(store), *flags])


def _write_agents(path, mutate=None):
    source = (
        Path(checker.__file__).resolve().parents[2]
        / ".agent"
        / "config"
        / "agents.json"
    )
    value = json.loads(source.read_text(encoding="utf-8"))
    if mutate is not None:
        mutate(value)
    path.write_text(json.dumps(value), encoding="utf-8")


def _synthetic_agents(tmp_path):
    """Before: tmp_path es un fixture de agentes. During: anade BA999 y tres candidatos identicos. After: devuelve la declaracion sintetica aislada."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    agents = tmp_path / "agents.json"
    _write_agents(agents)
    document = json.loads(agents.read_text(encoding="utf-8"))
    instance_id, account = next(
        (instance, value)
        for instance, value in document["cuentas_claude"].items()
        if value != "alvarovans"
    )
    entry = {
        "backend": "claude",
        "family": "claude",
        "model": "claude-sintetico",
        "nivel": "base",
        "niveles": ["base"],
        "esfuerzo": "medio",
        "status": "active",
        "canal": "t3_session",
    }
    candidate = {
        "tipo": "t3_session",
        "familia": "claude",
        "nivel": "medio",
        "instanceId": instance_id,
        "model": "claude-sintetico",
        "effort": "high",
        "cuenta": account,
        "registro_backend_key": "BA999",
        "orden": {"messageId": "1a2b3c4d-1111-4111-8111-111111111111"},
    }
    assert candidate["nivel"] not in entry["niveles"]
    assert entry["niveles"] == ["base"]
    resolver = checker._load_assignment_resolver()
    for post in ("im.revisor", "tr.triador", "tr.escritor"):
        assert any(
            resolver.NIVELES.index(item)
            <= resolver.NIVELES.index(document["asignaciones"][post]["nivel"])
            for item in entry["niveles"]
        )
    assert resolver.normalize_effort(candidate["effort"]) != entry["esfuerzo"]
    assert candidate["effort"] != entry["esfuerzo"]
    assert resolver.normalize_effort(candidate["effort"]) != candidate["effort"]
    document["ensemble_registry"]["backend_keys"]["BA999"] = entry
    for post in ("im.revisor", "tr.triador", "tr.escritor"):
        document["asignaciones"][post]["candidatos"].insert(
            0, json.loads(json.dumps(candidate))
        )
    agents.write_text(json.dumps(document), encoding="utf-8")
    return agents, candidate, entry


def _copy_flight_modules(tmp_path, resolver_source, checker_source=None):
    """Before: tmp_path es una carpeta temporal. During: copia los tres modulos vecinos. After: devuelve sus rutas."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    resolver_path = tmp_path / "resolver_asignacion.py"
    checker_path = tmp_path / "check_cell_conformance.py"
    registry_path = tmp_path / "registry_ops.py"
    resolver_path.write_text(resolver_source, encoding="utf-8")
    checker_path.write_text(
        checker_source or Path(checker.__file__).read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    registry_path.write_text(
        Path(checker.__file__).with_name("registry_ops.py").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    return resolver_path, checker_path, registry_path


def _rule1_session(tmp_path, kind):
    """Before: hay una declaracion sintetica. During: crea alta regla 2 y la reescribe como recibo regla 1. After: devuelve registro, agentes, sesion y hash antiguo."""
    agents, candidate, entry = _synthetic_agents(tmp_path / "fixture")
    started = (
        "2026-12-10T10:00:00+01:00" if kind == "tr" else "2026-11-24T10:00:00+01:00"
    )
    _registry, current = _r3_hashed_session(
        tmp_path / "alta", kind, agents, started=started
    )
    document = json.loads(agents.read_text(encoding="utf-8"))
    assignments = document["asignaciones"]
    old_hash = hashlib.sha256(
        json.dumps(
            assignments,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode("ascii")
    ).hexdigest()[:16]
    old_session = json.loads(json.dumps(current))
    posts = ("im.revisor",) if kind == "im" else ("tr.triador", "tr.escritor")
    for post in posts:
        old_session["celda_asignacion"]["resolucion"]["puestos"][post]["esfuerzo"] = (
            entry["esfuerzo"]
        )
    product_resolver = checker._load_assignment_resolver()
    product_document, product_assignments = product_resolver.load_declaration(agents)
    product_backends = product_document["ensemble_registry"]["backend_keys"]
    for post in posts:
        expected = product_resolver.resolve(
            product_assignments, post, product_backends
        )["info"]["esfuerzo"]
        assert (
            old_session["celda_asignacion"]["resolucion"]["puestos"][post]["esfuerzo"]
            == entry["esfuerzo"]
        )
        assert expected != entry["esfuerzo"]
        assert (
            old_session["celda_asignacion"]["resolucion"]["puestos"][post]["esfuerzo"]
            != expected
        )
    if kind == "im":
        old_session["celda_asignacion"]["resolucion"]["parametros"]["esfuerzo"] = entry[
            "esfuerzo"
        ]
        old_session["celda"]["esfuerzo"] = entry["esfuerzo"]
    old_session["celda_asignacion"]["hash"] = old_hash
    assert old_hash != current["celda_asignacion"]["hash"]
    assert (
        old_session["celda_asignacion"]["resolucion"]["puestos"][posts[0]]["esfuerzo"]
        != candidate["effort"]
    )
    old_registry = tmp_path / f"rule1-{kind}.json"
    _write_registry(old_registry, [old_session])
    return old_registry, agents, old_session, entry


def _assert_t03_old_rule_conforms(module, tmp_path, kind):
    """Before: existe un recibo regla 1 con esfuerzo de registro. During: ejecuta el checker por tipo. After: rc 0 y hash antiguo distinto al vivo."""
    registry, agents, session, _entry = _rule1_session(tmp_path, kind)
    store = tmp_path / f"store-{kind}.sqlite"
    _write_store(store, [])
    assert (
        module.main(
            [
                "--registry",
                str(registry),
                "--store",
                str(store),
                "--agents-json",
                str(agents),
                f"--check-{kind}",
            ]
        )
        == 0
    ), "t03 el recibo de regla 1 debe conformar"

    document = json.loads(agents.read_text(encoding="utf-8"))
    product_resolver = checker._load_assignment_resolver()
    live_hash = product_resolver.short_hash(document["asignaciones"])
    assert session["celda_asignacion"]["hash"] != live_hash
    if kind == "tr":
        assert session["celda_asignacion"]["resolucion"]["parametros"] == {}
        assert "esfuerzo" not in session["celda"]


def _assert_t04_changed_field_is_violation(module, tmp_path, kind, field):
    """Before: existe un alta nueva sintetica. During: altera solo esfuerzo o nivel del puesto. After: el checker devuelve rc 2 con hash y celda intactos."""
    agents, candidate, entry = _synthetic_agents(tmp_path / "fixture")
    started = (
        "2026-12-10T10:00:00+01:00" if kind == "tr" else "2026-11-24T10:00:00+01:00"
    )
    _registry, session = _r3_hashed_session(
        tmp_path / "alta", kind, agents, started=started
    )
    broken = json.loads(json.dumps(session))
    post = "im.revisor" if kind == "im" else "tr.triador"
    original_cell = json.dumps(broken["celda"], sort_keys=True)
    if field == "esfuerzo":
        broken["celda_asignacion"]["resolucion"]["puestos"][post][field] = entry[
            "esfuerzo"
        ]
        assert entry["esfuerzo"] != candidate["effort"]
    else:
        current_level = broken["celda_asignacion"]["resolucion"]["puestos"][post][
            "nivel"
        ]
        broken["celda_asignacion"]["resolucion"]["puestos"][post][field] = next(
            level
            for level in ("base", "medio", "alto", "premium")
            if level != current_level
        )
    assert broken["celda_asignacion"]["hash"] == session["celda_asignacion"]["hash"]
    assert json.dumps(broken["celda"], sort_keys=True) == original_cell
    bad_registry = tmp_path / f"broken-{kind}-{field}.json"
    _write_registry(bad_registry, [broken])
    store = tmp_path / f"store-{kind}-{field}.sqlite"
    _write_store(store, [])
    assert (
        module.main(
            [
                "--registry",
                str(bad_registry),
                "--store",
                str(store),
                "--agents-json",
                str(agents),
                f"--check-{kind}",
            ]
        )
        == 2
    ), f"t04 la mutacion {field} debe dar rc 2"


def _assert_t04_new_alta_conforms(module, tmp_path, kind):
    """Before: existe un alta sintetica sin mutar. During: ejecuta el checker por tipo. After: la alta nueva devuelve rc 0."""
    agents, _candidate, _entry = _synthetic_agents(tmp_path / "fixture")
    started = (
        "2026-12-10T10:00:00+01:00" if kind == "tr" else "2026-11-24T10:00:00+01:00"
    )
    registry, _session_value = _r3_hashed_session(
        tmp_path / "alta", kind, agents, started=started
    )
    store = tmp_path / f"store-{kind}.sqlite"
    _write_store(store, [])
    assert (
        module.main(
            [
                "--registry",
                str(registry),
                "--store",
                str(store),
                "--agents-json",
                str(agents),
                f"--check-{kind}",
            ]
        )
        == 0
    )


def test_t03_rule1_receipts_conform_by_type(tmp_path):
    """Before: hay recibos regla 1 sinteticos. During: monta IM y TR con serializacion calculada en el test. After: ambos siguen conformes."""
    for kind in ("im", "tr"):
        _assert_t03_old_rule_conforms(checker, tmp_path / kind, kind)


def test_t03_mutation_hash_rule_is_required_for_old_receipts(tmp_path):
    """Before: una copia sin mutar acepta regla 1. During: quita la regla del hash. After: el mutante cae por t-03."""
    source = (
        Path(checker.__file__)
        .with_name("resolver_asignacion.py")
        .read_text(encoding="utf-8")
    )
    needle = '        {"regla": REGLA_RESOLUCION, "asignaciones": asignaciones},\n'
    assert source.count(needle) == 1
    mutant_source = source.replace(needle, "        asignaciones,\n")
    control_folder = tmp_path / "control"
    mutant_folder = tmp_path / "mutant"
    _control_resolver, control_checker_path, _control_registry = _copy_flight_modules(
        control_folder, source
    )
    _mutant_resolver, mutant_checker_path, _mutant_registry = _copy_flight_modules(
        mutant_folder, mutant_source
    )
    control = _load_checker_copy(control_checker_path, "checker_t03_control")
    mutant = _load_checker_copy(mutant_checker_path, "checker_t03_mutant")
    for kind in ("im", "tr"):
        _assert_t03_old_rule_conforms(control, tmp_path / f"control-run-{kind}", kind)
        with pytest.raises(
            AssertionError, match="t03 el recibo de regla 1 debe conformar"
        ):
            _assert_t03_old_rule_conforms(mutant, tmp_path / f"mutant-run-{kind}", kind)


def test_t04_new_alta_rejects_effort_and_level_mutations(tmp_path):
    """Before: altas sinteticas nuevas estan congeladas. During: cambia esfuerzo o nivel por tipo. After: cada alteracion devuelve rc 2."""
    for kind in ("im", "tr"):
        _assert_t04_new_alta_conforms(checker, tmp_path / f"positive-{kind}", kind)
        _assert_t04_changed_field_is_violation(
            checker, tmp_path / f"effort-{kind}", kind, "esfuerzo"
        )
        _assert_t04_changed_field_is_violation(
            checker, tmp_path / f"level-{kind}", kind, "nivel"
        )


def test_t04_mutation_effort_tolerance_must_be_rejected(tmp_path):
    """Before: el checker rechaza esfuerzo de registro en alta nueva. During: muta la comparacion. After: la copia intacta pasa y el mutante falla t-04."""
    source = Path(checker.__file__).read_text(encoding="utf-8")
    needle = '                    "esfuerzo": info["esfuerzo"],\n'
    assert source.count(needle) == 1
    mutant_source = source.replace(
        needle,
        """                    "esfuerzo": (
                        stored[post]["esfuerzo"]
                        if current["candidato"].get("registro_backend_key")
                        and stored[post]["esfuerzo"]
                        == backend_keys[current["candidato"]["registro_backend_key"]][
                            "esfuerzo"
                        ]
                        else info["esfuerzo"]
                    ),
""",
    )
    control_folder = tmp_path / "control"
    mutant_folder = tmp_path / "mutant"
    _control_resolver, control_checker_path, _control_registry = _copy_flight_modules(
        control_folder,
        Path(checker.__file__)
        .with_name("resolver_asignacion.py")
        .read_text(encoding="utf-8"),
        source,
    )
    _mutant_resolver, mutant_checker_path, _mutant_registry = _copy_flight_modules(
        mutant_folder,
        Path(checker.__file__)
        .with_name("resolver_asignacion.py")
        .read_text(encoding="utf-8"),
        mutant_source,
    )
    control = _load_checker_copy(control_checker_path, "checker_t04_effort_control")
    mutant = _load_checker_copy(mutant_checker_path, "checker_t04_effort_mutant")
    for kind in ("im", "tr"):
        _assert_t04_changed_field_is_violation(
            control, tmp_path / f"control-run-{kind}", kind, "esfuerzo"
        )
        with pytest.raises(
            AssertionError, match="t04 la mutacion esfuerzo debe dar rc 2"
        ):
            _assert_t04_changed_field_is_violation(
                mutant, tmp_path / f"mutant-run-{kind}", kind, "esfuerzo"
            )


def test_t04_mutation_level_tolerance_must_be_rejected(tmp_path):
    """Before: el checker compara el nivel resuelto. During: muta la comparacion. After: la copia intacta pasa y el mutante falla t-04."""
    source = Path(checker.__file__).read_text(encoding="utf-8")
    needle = '                    "nivel": current["nivel_puesto"],\n'
    assert source.count(needle) == 1
    mutant_source = source.replace(
        needle, '                    "nivel": stored[post]["nivel"],\n'
    )
    control_folder = tmp_path / "control"
    mutant_folder = tmp_path / "mutant"
    _control_resolver, control_checker_path, _control_registry = _copy_flight_modules(
        control_folder,
        Path(checker.__file__)
        .with_name("resolver_asignacion.py")
        .read_text(encoding="utf-8"),
        source,
    )
    _mutant_resolver, mutant_checker_path, _mutant_registry = _copy_flight_modules(
        mutant_folder,
        Path(checker.__file__)
        .with_name("resolver_asignacion.py")
        .read_text(encoding="utf-8"),
        mutant_source,
    )
    control = _load_checker_copy(control_checker_path, "checker_t04_level_control")
    mutant = _load_checker_copy(mutant_checker_path, "checker_t04_level_mutant")
    for kind in ("im", "tr"):
        _assert_t04_changed_field_is_violation(
            control, tmp_path / f"control-run-{kind}", kind, "nivel"
        )
        with pytest.raises(AssertionError, match="t04 la mutacion nivel debe dar rc 2"):
            _assert_t04_changed_field_is_violation(
                mutant, tmp_path / f"mutant-run-{kind}", kind, "nivel"
            )


def _expected_lens_pair(document, author_family):
    """Before: ``document`` contiene la declaracion viva de la escalera.

    During: reproduce localmente el filtro ordenado de ``lentes_p34`` sin
        importar el registry, el resolver ni ninguna otra funcion productiva.
    After: devuelve las dos primeras etiquetas de familias elegibles distintas.
    """
    staircase = document["asignaciones"]["lentes_p34"]
    levels = {"base": 0, "medio": 1, "alto": 2}
    allowed = levels[staircase["nivel"]]
    excluded = set(
        document["ensemble_registry"]["eligible_coverage"]["MANAGER_REVIEW:repo_motor"][
            "excluded_backend_keys"
        ]
    )
    backend_keys = document["ensemble_registry"]["backend_keys"]
    author_key = (author_family or "").casefold()
    seen_keys = set()
    seen_families = set()
    selected = []
    for candidate in staircase["candidatos"]:
        key = candidate.get("backend_key") or candidate.get("registro_backend_key")
        if not key or key in seen_keys or key in excluded:
            continue
        seen_keys.add(key)
        marker = candidate.get("cuenta_como_lente")
        explicit_coverage = isinstance(marker, dict) and bool(marker.get("messageId"))
        if candidate.get("auto_select") is False and not explicit_coverage:
            continue
        entry = backend_keys[key]
        family = entry["family"]
        family_key = family.casefold()
        if family_key == author_key or family_key in seen_families:
            continue
        entry_levels = entry.get("niveles") or [entry.get("nivel")]
        if not explicit_coverage and not any(
            levels[level] <= allowed for level in entry_levels
        ):
            continue
        selected.append(f"{entry['backend']}|{entry['model']}")
        seen_families.add(family_key)
        if len(selected) == 2:
            return selected
    raise AssertionError("la escalera no tiene dos familias elegibles")


def _first_candidate(candidates, predicate):
    """Before: ``candidates`` contiene el panel de un puesto.
    During: filtra por una propiedad de datos estable, no por posición.
    After: devuelve el primero que cumple o falla con mensaje si no hay ninguno.
    """
    matches = [candidate for candidate in candidates if predicate(candidate)]
    assert matches, f"ningun candidato cumple el predicado: {candidates!r}"
    return matches[0]


def _run_new(registry, store, agents, flag):
    return checker.main(
        [
            "--registry",
            str(registry),
            "--store",
            str(store),
            "--agents-json",
            str(agents),
            flag,
        ]
    )


def _assert_mode_diagnostic(capsys, result, mode, expected, cause, session_code=None):
    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert result == expected
    assert captured.out.strip() == (
        f"check_cell_conformance: {mode}={expected} rc={expected}"
    )
    status = "VIOLACION" if expected == 2 else "NO MEDIDO"
    assert f"{status} {mode}:" in output
    assert cause in output
    if session_code is not None:
        assert f"sesion={session_code}" in output


def _load_checker_from(path, name):
    """Carga una copia del checker para verificar mutaciones sin tocar el modulo real."""
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_checker_copy(path, name):
    """Before: path contiene un checker aislado. During: conserva loaders auxiliares productivos y el resolvedor vecino. After: devuelve el checker aislado ejecutable."""
    module = _load_checker_from(path, name)
    module._load_account_cycle_module = checker._load_account_cycle_module
    module._load_store_module = checker._load_store_module
    return module


@pytest.fixture
def fixtures(tmp_path):
    registry, store = tmp_path / "registry.json", tmp_path / "state.sqlite"
    _write_registry(registry, [])
    _write_store(store, [])
    return registry, store


def test_post_cutoff_im_requires_declared_complete_cell(fixtures, tmp_path):
    registry, store = fixtures
    agents = tmp_path / "agents.json"
    _write_agents(agents)
    _write_registry(
        registry,
        [_session("IM-new", started="2026-11-24T00:00:00+01:00", celda=_cell())],
    )
    assert _run_new(registry, store, agents, "--check-im") == 0

    missing = tmp_path / "agents-missing.json"
    _write_agents(missing, lambda value: value.pop("celdas"))
    assert _run_new(registry, store, missing, "--check-im") == 2

    malformed = [
        lambda value: value["celdas"]["im"]["builder"].update(backend_key="BA-NO"),
        lambda value: value["celdas"]["im"].update(nivel="alto"),
        lambda value: value["celdas"]["im"].update(
            cuenta={"preferente": "otro", "refugio": "brabander"}
        ),
        lambda value: value["celdas"]["im"].update(
            fase_B_subagentes_largos_claude=True
        ),
        lambda value: value["celdas"]["im"].update(fase_aplicable=["A", "E"]),
        lambda value: value["celdas"]["im"].update(fase_aplicable=[{"fase": "A"}]),
    ]
    for index, mutate in enumerate(malformed):
        candidate = tmp_path / f"agents-malformed-{index}.json"
        _write_agents(candidate, mutate)
        assert _run_new(registry, store, candidate, "--check-im") == 2

    divergent = tmp_path / "agents-copy-divergent.json"
    _write_agents(divergent, lambda value: value["celdas"]["im"].update(nivel="alto"))
    assert _run_new(registry, store, divergent, "--check-im") == 2


def test_post_cutoff_tr_uses_declared_models(fixtures, tmp_path):
    registry, store = fixtures
    agents = tmp_path / "agents.json"
    _write_agents(agents)
    session = _session(
        "TR-new",
        role="triaje",
        started="2026-11-24T00:00:00+01:00",
        celda={"triador": "nan/gemma4", "revisor": "mimo-v2.6-flash"},
    )
    _write_registry(registry, [session])
    assert _run_new(registry, store, agents, "--check-tr") == 0
    session["celda"]["revisor"] = "claude-sonnet-5"
    _write_registry(registry, [session])
    assert _run_new(registry, store, agents, "--check-tr") == 2
    missing = tmp_path / "agents-no-tr.json"
    _write_agents(missing, lambda value: value["celdas"].pop("tr"))
    assert _run_new(registry, store, missing, "--check-tr") == 2


def test_post_cutoff_tr_validates_declared_account_cycle(fixtures, tmp_path):
    """Before: --check-tr ignora la cuenta declarada.

    During: muta solo ``celdas.tr.cuenta`` en ficheros agents aislados.
    After: el valor del ciclo pasa y un valor divergente falla cerrado.
    """
    registry, store = fixtures
    session = _session(
        "TR-account",
        role="triaje",
        started="2026-11-24T00:00:00+01:00",
        celda={"triador": "nan/gemma4", "revisor": "mimo-v2.6-flash"},
    )
    _write_registry(registry, [session])
    expected = {"preferente": "alvarovans", "refugio": "brabander"}
    valid = tmp_path / "agents-tr-account-valid.json"
    _write_agents(valid, lambda value: value["celdas"]["tr"].update(cuenta=expected))
    assert _run_new(registry, store, valid, "--check-tr") == 0

    invalid = tmp_path / "agents-tr-account-invalid.json"
    _write_agents(
        invalid,
        lambda value: value["celdas"]["tr"].update(
            cuenta={"preferente": "brabander", "refugio": "alvarovans"}
        ),
    )
    assert _run_new(registry, store, invalid, "--check-tr") == 2


def test_declaration_scope_is_per_mode(fixtures, tmp_path):
    """Cada modo lee solo su celda: --check-im no lee celdas.tr ni al reves.

    Before: la declaracion se validaba entera en cualquier modo con sesion nueva,
        asi que una celda rota marcaba de rojo al comprobador de la otra.
    During: ``_load_cell_declaration`` solo valida las celdas que pide el modo.
    After: celdas.tr ausente deja ``--check-im`` en verde y celdas.im ausente
        deja ``--check-tr`` en verde; cada modo sigue fallando en su propia celda.
    """
    registry, store = fixtures
    no_tr = tmp_path / "agents-scope-no-tr.json"
    _write_agents(no_tr, lambda value: value["celdas"].pop("tr"))
    _write_registry(
        registry,
        [_session("IM-new", started="2026-11-24T00:00:00+01:00", celda=_cell())],
    )
    assert _run_new(registry, store, no_tr, "--check-im") == 0

    no_im = tmp_path / "agents-scope-no-im.json"
    _write_agents(no_im, lambda value: value["celdas"].pop("im"))
    _write_registry(
        registry,
        [
            _session(
                "TR-new",
                role="triaje",
                started="2026-11-24T00:00:00+01:00",
                celda={"triador": "nan/gemma4", "revisor": "mimo-v2.6-flash"},
            )
        ],
    )
    assert _run_new(registry, store, no_im, "--check-tr") == 0
    _write_registry(
        registry,
        [_session("IM-new", started="2026-11-24T00:00:00+01:00", celda=_cell())],
    )
    assert _run_new(registry, store, no_im, "--check-im") == 2


def test_legacy_only_does_not_read_agents_json(fixtures, tmp_path):
    registry, store = fixtures
    _write_registry(registry, [_session("IM-old", celda=_cell())])
    missing = tmp_path / "does-not-exist.json"
    assert (
        checker.main(
            [
                "--registry",
                str(registry),
                "--store",
                str(store),
                "--agents-json",
                str(missing),
                "--check-im",
            ]
        )
        == 0
    )


def test_declared_model_pattern_has_boundaries():
    assert checker._model_pattern("claude-sonnet-5").search("claude-sonnet-5")
    assert checker._model_pattern("claude-sonnet-5").search("claude sonnet 5")
    assert not checker._model_pattern("claude-sonnet-5").search("claude-sonnet-5-5")
    assert not checker._model_pattern("gemma4").search("antigemma4")
    assert not checker._model_pattern("gemma4").search("gemma4flash")


def test_direct_caller_without_declaration_loads_default(fixtures):
    """Un llamador directo sin declaracion mide de verdad (hallazgo V1 MAYOR).

    Before: ``check_im``/``check_tr`` devolvian ``RC_VIOLATION`` a cualquier
        llamador que no aportara ``declaration``; el detector cableado
        ``flight_stall_check.py:1070`` llama ``check_tr`` sin tercer argumento,
        asi que pasaria a avisar "celda triaje no conforme" sobre una celda
        conforme (un guard que miente es peor que un guard ausente).
    During: si el llamador no trae declaracion y alguna sesion sujeta a las
        reglas nuevas lo exige, la resuelve perezosamente desde ``agents.json``
        por defecto; una lectura ilegible sigue siendo violacion cerrada.
    After: la sesion TR conforme con ``started`` ausente da rc 0 por API
        directa, igual que por CLI.
    """
    registry, _store = fixtures
    _write_registry(
        registry,
        [
            _session(
                "TR-direct",
                role="triaje",
                started=None,
                celda={"triador": "nan/gemma4", "revisor": "mimo-v2.6-flash"},
            ),
            _session("IM-direct", started=None, celda=_cell()),
        ],
    )
    sessions = json.loads(Path(registry).read_text(encoding="utf-8"))["sessions"]
    assert checker.check_tr(sessions, "2026-11-15") == 0
    assert checker.check_im(sessions, "2026-11-15") == 0


def test_direct_caller_declaration_unreadable_is_violation_not_exception(
    fixtures, monkeypatch
):
    """La carga perezosa falla cerrada SIN excepcion para el llamador directo.

    Before: la resolucion interna podia elevar ``CellDeclarationError`` fuera de
        ``_run_mode``, que es el unico traductor conocido a rc.
    During: el fallback captura ese error y devuelve ``None``.
    After: los dos modos devuelven rc 2 sin propagar excepcion al consumidor.
    """
    registry, _store = fixtures
    _write_registry(
        registry,
        [
            _session(
                "TR-broken",
                role="triaje",
                started=None,
                celda={"triador": "nan/gemma4", "revisor": "mimo-v2.6-flash"},
            ),
            _session("IM-broken", started=None, celda=_cell()),
        ],
    )
    sessions = json.loads(Path(registry).read_text(encoding="utf-8"))["sessions"]
    monkeypatch.setattr(
        checker, "_default_agents_json_path", lambda: Path("no-existe-221d.json")
    )
    assert checker.check_tr(sessions, "2026-11-15") == 2
    assert checker.check_im(sessions, "2026-11-15") == 2


def test_re_triador_y_revisor_tr_siguen_patrones_de_modulo():
    """Contrato del consumidor fuera del FLT: registry_ops los lee por nombre.

    Before: ``registry_ops._validate_cell_requirements`` usa
        ``checker.RE_TRIADOR`` y ``checker.RE_REVISOR_TR`` como atributos de
        modulo en cada alta de triaje.
    During: los dos patrones siguen existiendo y casan con el par legacy del
        canon P35 sin relajar sus bordes.
    After: los cuatro casos (par legacy y sus dos rechazos tipicos) se cumplen.
    """
    assert checker.RE_TRIADOR.search("nan/gemma4")
    assert not checker.RE_TRIADOR.search("antigemma4")
    assert checker.RE_REVISOR_TR.search("mimo-v2.6-flash")
    assert not checker.RE_REVISOR_TR.search("glm5.3-flash")


def test_post_cutoff_mutation_missing_nivel_is_violation(fixtures, tmp_path):
    registry, store = fixtures
    agents = tmp_path / "agents.json"
    _write_agents(agents)
    cell = _cell()
    cell.pop("nivel")
    _write_registry(
        registry,
        [
            _session(
                "IM-mutation-nivel", started="2026-11-24T00:00:00+01:00", celda=cell
            )
        ],
    )
    assert _run_new(registry, store, agents, "--check-im") == 2


def test_post_cutoff_mutation_wrong_esfuerzo_is_violation(fixtures, tmp_path):
    registry, store = fixtures
    agents = tmp_path / "agents.json"
    _write_agents(agents)
    cell = _cell()
    cell["esfuerzo"] = "medio"
    _write_registry(
        registry,
        [
            _session(
                "IM-mutation-esfuerzo", started="2026-11-24T00:00:00+01:00", celda=cell
            )
        ],
    )
    assert _run_new(registry, store, agents, "--check-im") == 2


def test_post_cutoff_mutation_wrong_cuenta_is_violation(fixtures, tmp_path):
    registry, store = fixtures
    agents = tmp_path / "agents.json"
    _write_agents(agents)
    cell = _cell()
    cell["cuenta"] = {"preferente": "brabander", "refugio": "alvarovans"}
    _write_registry(
        registry,
        [
            _session(
                "IM-mutation-cuenta", started="2026-11-24T00:00:00+01:00", celda=cell
            )
        ],
    )
    assert _run_new(registry, store, agents, "--check-im") == 2


@pytest.mark.parametrize(
    "missing",
    ["v1", "nivel", "esfuerzo", "cuenta", "fase"],
    ids=["sin_v1", "sin_nivel", "sin_esfuerzo", "sin_cuenta", "sin_fase"],
)
def test_229y_y08_fila_sin_recibo(missing, fixtures, tmp_path):
    """Before: una fila nueva puede omitir un campo de su celda.
    During: quita solo el campo parametrizado y mide la fila sin recibo.
    After: omitir v1 pasa, pero omitir cualquier otro campo devuelve violacion.
    """
    registry, store = fixtures
    agents = tmp_path / "agents.json"
    _write_agents(agents)
    cell = _cell()
    if missing in cell:
        cell.pop(missing)
    _write_registry(
        registry,
        [_session("IM-229y-y08", started="2026-11-24T00:00:00+01:00", celda=cell)],
    )
    expected = 0 if missing == "v1" else 2
    result = _run_new(registry, store, agents, "--check-im")
    assert result == expected, f"y-08: missing={missing!r}, result={result}"


def test_retroactive_cutoff_preserves_legacy_and_rejects_new_contract(
    fixtures, tmp_path
):
    registry, store = fixtures
    agents = tmp_path / "agents.json"
    _write_agents(agents)
    cell = _cell()
    for key in ("nivel", "esfuerzo", "cuenta", "fase"):
        cell.pop(key)
    _write_registry(
        registry, [_session("IM-old", started="2026-11-10T00:00:00+01:00", celda=cell)]
    )
    assert _run_new(registry, store, agents, "--check-im") == 0
    _write_registry(
        registry, [_session("IM-new", started="2026-11-24T00:00:00+01:00", celda=cell)]
    )
    assert _run_new(registry, store, agents, "--check-im") == 2
    _write_registry(registry, [_session("IM-unknown", started=None, celda=cell)])
    assert _run_new(registry, store, agents, "--check-im") == 2


def test_read_only_conforme_rc0(fixtures):
    registry, store = fixtures
    im = _session("IM-1", celda=_cell())
    tr = _session(
        "TR-1",
        "triaje",
        celda={
            "triador": "gemma4",
            "revisor": "mimo-v2.6-flash",
            "lentes": ["glm", "deepseek"],
        },
    )
    old = _session("IM-old", started="2026-11-09T23:59:00+01:00")
    _write_registry(registry, [old, im, tr])
    _write_store(
        store,
        [
            {
                "thread_id": "thread:delegated-task:one",
                "account": "codex-a",
                "payload": {
                    "lineage": {
                        "parentThreadId": "mcp:IM-1",
                        "relationshipToParent": "subagent",
                    }
                },
            }
        ],
    )
    assert _run(registry, store, "--read-only") == 0


def test_no_medido_nunca_verde(tmp_path):
    registry = tmp_path / "missing.json"
    assert checker.main(["--registry", str(registry), "--check-im"]) == 3


def test_registry_none_no_medido_rc3(tmp_path, monkeypatch):
    monkeypatch.delenv("FLIGHT_DIR", raising=False)
    assert checker.main(["--check-im"]) == 3


def test_store_inexistente_no_medido_rc3(fixtures):
    registry, _ = fixtures
    _write_registry(registry, [_session("IM-1", celda=_cell())])
    assert _run(registry, registry.parent / "missing.sqlite", "--check-pairing") == 3


def test_read_only_no_escribe(fixtures):
    registry, store = fixtures
    session = _session("IM-1", celda=_cell())
    _write_registry(registry, [session])
    _write_store(
        store,
        [
            {
                "thread_id": "thread:delegated-task:one",
                "account": "codex-a",
                "payload": {},
            }
        ],
    )
    before = {
        path: hashlib.sha256(path.read_bytes()).digest() for path in (registry, store)
    }
    _run(registry, store, "--read-only")
    assert before == {
        path: hashlib.sha256(path.read_bytes()).digest() for path in (registry, store)
    }


def test_direct_return_diagnostic_im(fixtures, capsys):
    registry, store = fixtures
    _write_registry(
        registry,
        [_session("IM-diag", celda={"builder": "claude", "revisor": "nan"})],
    )

    result = _run(registry, store, "--check-im")

    _assert_mode_diagnostic(capsys, result, "im", 2, "builder", "IM-diag")


def test_direct_return_diagnostic_tr(fixtures, capsys):
    registry, store = fixtures
    _write_registry(
        registry,
        [_session("TR-diag", "triaje", celda={"triador": "gemma4"})],
    )

    result = _run(registry, store, "--check-tr")

    _assert_mode_diagnostic(capsys, result, "tr", 2, "triador/revisor", "TR-diag")


def test_direct_return_diagnostic_lenses(fixtures, capsys):
    registry, store = fixtures
    _write_registry(registry, [_session("LENSES-diag", celda={"lentes": ["glm"]})])

    result = _run(registry, store, "--check-lenses")

    _assert_mode_diagnostic(capsys, result, "lenses", 2, "lentes", "LENSES-diag")


def test_direct_return_diagnostic_cutoff(fixtures, capsys):
    registry, store = fixtures
    _write_registry(registry, [_session("CUTOFF-diag")])

    result = _run(registry, store, "--check-cutoff")

    _assert_mode_diagnostic(capsys, result, "cutoff", 3, "sesiones previas")


def test_direct_return_diagnostic_pairing(fixtures, capsys):
    registry, store = fixtures
    _write_registry(
        registry,
        [_session("PAIRING-diag", celda={"builder": "codex luna"})],
    )

    result = _run(registry, store, "--check-pairing")

    _assert_mode_diagnostic(
        capsys, result, "pairing", 3, "builder.threadId", "PAIRING-diag"
    )


def test_direct_return_diagnostic_im_vivos(fixtures, capsys):
    registry, store = fixtures
    _three_ims(registry)

    result = _run(registry, store, "--check-im-vivos")

    _assert_mode_diagnostic(capsys, result, "im-vivos", 2, "maximo 2 IM vivos", "IM-2")


def test_direct_return_diagnostic_im_cuentas(fixtures, capsys):
    registry, store = fixtures
    sessions = [
        _session(f"CUENTAS-diag-{index}", celda=_cell(f"thread:delegated-task:{index}"))
        for index in range(2)
    ]
    _write_registry(registry, sessions)
    _write_store(
        store,
        [
            {
                "thread_id": f"thread:delegated-task:{index}",
                "account": "codex-same",
                "payload": {},
            }
            for index in range(2)
        ],
    )

    result = _run(registry, store, "--check-im-cuentas")

    _assert_mode_diagnostic(
        capsys, result, "im-cuentas", 2, "cuentas provider", "CUENTAS-diag-0"
    )


def test_diagnostic_mutant_without_common_emission_is_red(tmp_path, capsys):
    registry = tmp_path / "registry.json"
    store = tmp_path / "state.sqlite"
    _write_registry(
        registry,
        [_session("IM-mutant", celda={"builder": "claude", "revisor": "nan"})],
    )
    _write_store(store, [])
    source = Path(checker.__file__).read_text(encoding="utf-8")
    needle = 'print(f"{status} {mode}: {label}{detail}", file=sys.stderr)'
    assert source.count(needle) == 1
    mutant_path = tmp_path / "checker_diagnostic_mutant.py"
    mutant_path.write_text(source.replace(needle, "pass"), encoding="utf-8")
    mutant = _load_checker_from(mutant_path, "checker_diagnostic_mutant")

    assert (
        mutant.main(["--registry", str(registry), "--store", str(store), "--check-im"])
        == 2
    )
    captured = capsys.readouterr()
    assert captured.out.strip() == "check_cell_conformance: im=2 rc=2"
    with pytest.raises(AssertionError):
        assert "VIOLACION im:" in captured.err


def test_check_im_celda_valida_rc0(fixtures):
    registry, store = fixtures
    _write_registry(registry, [_session("IM-1", celda=_cell())])
    assert _run(registry, store, "--check-im") == 0


def test_check_im_sesion_unica_rc2(fixtures):
    registry, store = fixtures
    _write_registry(
        registry,
        [_session("IM-1", celda={"builder": "codex luna", "revisor": "codex luna"})],
    )
    assert _run(registry, store, "--check-im") == 2


def test_check_im_builder_dict_revisor_igual_al_nombre_rc2(fixtures):
    """c-02 (CO-69 ronda 5): con builder dict, la sesion unica se mide por name.

    Comparar contra ``str(builder)`` (el repr del dict) nunca casaba con el
    revisor y la celda daba rc 0: falso verde en la forma que el propio
    comprobador acepta (``_child_id`` lee ``threadId`` del dict).
    """
    registry, store = fixtures
    _write_registry(
        registry,
        [
            _session(
                "IM-1",
                celda={
                    "revisor": "codex luna",
                    "builder": {
                        "name": "codex luna",
                        "threadId": "thread:delegated-task:x",
                    },
                },
            )
        ],
    )
    assert _run(registry, store, "--check-im") == 2


@pytest.mark.parametrize(
    "revisor",
    [None, 1, {"a": 1}, "   "],
    ids=["null", "numero", "dict", "espacios"],
)
def test_check_im_revisor_no_textual_rc2(fixtures, revisor):
    """Barrido c-02 (CO-69 ronda 7): el revisor debe ser texto identificable.

    Solo un ``str`` con contenido tras ``strip`` cuenta como revisor; ``None``,
    numeros, objetos y solo-espacios no identifican a nadie.
    """
    registry, store = fixtures
    _write_registry(
        registry,
        [_session("IM-1", celda={"revisor": revisor, "builder": "codex luna"})],
    )
    assert _run(registry, store, "--check-im") == 2


@pytest.mark.parametrize(
    ("builder", "expected"),
    [
        ("anticodex", 2),
        ("codex luna", 0),
        ("codex-luna", 0),
    ],
    ids=["anticodex-rc2", "codex-espacio-rc0", "codex-guion-rc0"],
)
def test_check_im_builder_codex_con_frontera(fixtures, builder, expected):
    """MINOR-2 (BA03 ronda 7): ``"codex" in lowered`` no tenia frontera.

    Un builder "anticodex" se colaba como codex valido; ahora "codex" exige la
    misma frontera que "sol", y "codex luna" / "codex-luna" siguen valiendo.
    """
    registry, store = fixtures
    _write_registry(
        registry,
        [
            _session(
                "IM-1", celda={"revisor": "nan deepseek-v4-flash", "builder": builder}
            )
        ],
    )
    assert _run(registry, store, "--check-im") == expected


def test_check_im_builder_sol_rc2(fixtures):
    registry, store = fixtures
    _write_registry(
        registry,
        [_session("IM-1", celda={"builder": "codex gpt-5.6-sol", "revisor": "nan"})],
    )
    assert _run(registry, store, "--check-im") == 2


def test_check_im_builder_no_codex_rc2(fixtures):
    registry, store = fixtures
    _write_registry(
        registry,
        [_session("IM-1", celda={"builder": "claude sonnet", "revisor": "nan"})],
    )
    assert _run(registry, store, "--check-im") == 2


def test_check_im_builder_consola_no_es_sol_rc0(fixtures):
    registry, store = fixtures
    _write_registry(
        registry,
        [
            _session(
                "IM-1",
                celda={"builder": "codex/gpt-5.6-consola", "revisor": "nan"},
            )
        ],
    )
    assert _run(registry, store, "--check-im") == 0


def test_check_tr_par_valido_rc0(fixtures):
    registry, store = fixtures
    _write_registry(
        registry,
        [
            _session(
                "TR-1",
                "triaje",
                celda={"triador": "gemma4", "revisor": "mimo-v2.6-flash"},
            )
        ],
    )
    assert _run(registry, store, "--check-tr") == 0


def test_check_tr_sin_par_rc2(fixtures):
    registry, store = fixtures
    _write_registry(registry, [_session("TR-1", "triaje", celda={"triador": "gemma4"})])
    assert _run(registry, store, "--check-tr") == 2


def test_check_tr_triador_incorrecto_rc2(fixtures):
    registry, store = fixtures
    _write_registry(
        registry,
        [
            _session(
                "TR-1",
                "triaje",
                celda={"triador": "qwen3.8-flash", "revisor": "mimo-v2.6-flash"},
            )
        ],
    )
    assert _run(registry, store, "--check-tr") == 2


def test_check_tr_revisor_incorrecto_rc2(fixtures):
    """CO-69: triador correcto y revisor PRESENTE pero erroneo -> rc 2.

    Antes solo se medía el triador o la ausencia del par; el mutante que borra
    la condición del revisor en ``check_tr`` sobrevivía a la batería focal.
    """
    registry, store = fixtures
    _write_registry(
        registry,
        [
            _session(
                "TR-1",
                "triaje",
                celda={"triador": "gemma4", "revisor": "glm5.2"},
            )
        ],
    )
    assert _run(registry, store, "--check-tr") == 2


@pytest.mark.parametrize(
    ("campo", "valor"),
    [
        ("triador", {"a": "gemma4"}),
        ("triador", 1),
        ("revisor", {"a": "mimo-v2.6-flash"}),
        ("revisor", 1),
    ],
    ids=[
        "triador-dict-con-modelo",
        "triador-numero",
        "revisor-dict-con-modelo",
        "revisor-numero",
    ],
)
def test_check_tr_campos_no_textuales_rc2(fixtures, campo, valor):
    """Barrido c-03 (CO-69 ronda 7): triador/revisor deben ser texto.

    Antes se aplicaba ``str(...)`` al valor, asi que un objeto cuyo repr
    contuviera el modelo esperado se colaba (dict con ``gemma4`` o
    ``mimo-v2.6-flash`` en el repr); ahora solo cuenta texto.
    """
    registry, store = fixtures
    celda = {"triador": "gemma4", "revisor": "mimo-v2.6-flash"}
    celda[campo] = valor
    _write_registry(registry, [_session("TR-1", "triaje", celda=celda)])
    assert _run(registry, store, "--check-tr") == 2


@pytest.mark.parametrize(
    ("triador", "revisor", "expected"),
    [
        ("antigemma4", "mimo-v2.6-flash", 2),
        ("gemma4", "antimimo-v2.6-flash", 2),
        ("gemma4", "mimo-v2.6-flashfree", 2),
        ("gemma4", "mimo-v2.5", 2),
        ("gemma4", "glm5.3-flash", 2),
        ("gemma4", "nan/glm5.3-flash", 2),
        ("gemma4", "nan/mimo-v2.6-flash", 0),
        ("gemma4 (kilo)", "mimo-v2.6-flash", 0),
        ("gemma4", "mimo-v2.6-flash", 0),
    ],
    ids=[
        "antigemma4-rc2",
        "antimimo-rc2",
        "mimo-sufijo-largo-rc2",
        "mimo-version-distinta-rc2",
        "glm-antes-valido-rc2",
        "glm-con-prefijo-rc2",
        "mimo-con-prefijo-rc0",
        "gemma-con-sufijo-rc0",
        "par-exacto-rc0",
    ],
)
def test_check_tr_modelos_con_frontera(fixtures, triador, revisor, expected):
    """CO-69 ronda 9: el par TR exige frontera, como codex/sol.

    ``"gemma4" in triador`` aceptaba "antigemma4" y ``"mimo-v2.6-flash" in
    revisor`` aceptaba "antimimo-v2.6-flash"; ambos deben ser violacion.
    WOT-2026-163g: el literal del revisor paso de glm5.3-flash a
    mimo-v2.6-flash y las filas glm pasan de rc 0 a rc 2.
    """
    registry, store = fixtures
    _write_registry(
        registry,
        [_session("TR-1", "triaje", celda={"triador": triador, "revisor": revisor})],
    )
    assert _run(registry, store, "--check-tr") == expected


@pytest.mark.parametrize(
    "revisor",
    ["mimo-v2.6-flash", "nan/mimo-v2.6-flash"],
    ids=["mimo-plano", "mimo-con-prefijo-nan"],
)
def test_check_tr_revisor_mimo_rc0(fixtures, revisor):
    """Verify the replacement reviewer model is accepted in both forms.

    Before: the regex matched only ``glm5.3-flash`` and accepted its nan
    prefixed form. During: the d99b0f8a order replaces glm with mimo and the
    checker remains fail-closed for the new exact reviewer model. After: both
    mimo forms return rc 0; with the old regex this test stays red.
    """
    registry, store = fixtures
    _write_registry(
        registry,
        [
            _session(
                "TR-1",
                "triaje",
                celda={"triador": "gemma4", "revisor": revisor},
            )
        ],
    )
    assert _run(registry, store, "--check-tr") == 0


@pytest.mark.parametrize(
    "revisor",
    ["glm5.3-flash", "nan/glm5.3-flash"],
    ids=["glm-antes-valido", "glm-con-prefijo-nan"],
)
def test_check_tr_revisor_glm_rc2(fixtures, revisor):
    """Verify the superseded reviewer model is rejected fail-closed.

    Before: the regex matched ``glm5.3-flash`` and its nan prefixed form with
    rc 0. During: order d99b0f8a replaces glm with mimo, so both old forms
    must return rc 2. After: with the old regex this test stays red.
    """
    registry, store = fixtures
    _write_registry(
        registry,
        [
            _session(
                "TR-1",
                "triaje",
                celda={"triador": "gemma4", "revisor": revisor},
            )
        ],
    )
    assert _run(registry, store, "--check-tr") == 2


def test_check_tr_accepts_legacy_triador_dict_and_supervisor_alias(fixtures):
    """Accept the legacy TR cell shape without weakening model boundaries.

    Before: legacy TR cells used a ``triador`` dictionary and ``supervisor``
        alias instead of the canonical flat fields.
    During: check_tr reads the builder-style name and the reviewer alias only
        when the explicit reviewer key is absent.
    After: the legacy shape passes while a reviewer model with a bad boundary
        remains a violation.
    """
    registry, store = fixtures
    _write_registry(
        registry,
        [
            _session(
                "TR-legacy",
                "triaje",
                celda={
                    "triador": {"name": "opencode nan/gemma4 hijo"},
                    "supervisor": "opencode nan/mimo-v2.6-flash",
                },
            )
        ],
    )
    assert _run(registry, store, "--check-tr") == 0
    registry.write_text(
        json.dumps(
            {
                "sessions": [
                    _session(
                        "TR-legacy",
                        "triaje",
                        celda={
                            "triador": {"name": "gemma4"},
                            "revisor": "nan/mimo-v2.6-flashfree",
                            "supervisor": "nan/mimo-v2.6-flash",
                        },
                    )
                ]
            }
        )
        + "\n",
        encoding="utf-8",
    )
    assert _run(registry, store, "--check-tr") == 2


def test_check_lenses_prefers_session_entries_and_normalizes_dicts(fixtures):
    """Use session lenses first and normalize its supported entry shapes.

    Before: check_lenses inspected only ``celda.lentes`` and counted strings.
    During: it selects a non-empty session list, then reads ``modelo`` or
        ``lente`` from dictionaries while preserving textual entries.
    After: two distinct session models pass even when the cell fallback has
        only one lens, and a one-entry session list still fails.
    """
    registry, store = fixtures
    session = _session(
        "TR-lenses",
        "triaje",
        lentes=[{"modelo": "Model-A"}, {"lente": "lens-b"}],
        celda={"lentes": ["only-fallback"]},
    )
    _write_registry(registry, [session])
    assert _run(registry, store, "--check-lenses") == 0
    session["lentes"] = [{"modelo": "Model-A"}]
    _write_registry(registry, [session])
    assert _run(registry, store, "--check-lenses") == 2


def test_check_lenses_dos_rc0(fixtures):
    registry, store = fixtures
    _write_registry(registry, [_session("IM-1", celda=_cell())])
    assert _run(registry, store, "--check-lenses") == 0


def test_check_lenses_una_rc2(fixtures):
    registry, store = fixtures
    _write_registry(registry, [_session("IM-1", celda={"lentes": ["glm"]})])
    assert _run(registry, store, "--check-lenses") == 2


def test_check_lenses_duplicadas_rc2(fixtures):
    registry, store = fixtures
    _write_registry(registry, [_session("IM-1", celda={"lentes": ["glm", "glm"]})])
    assert _run(registry, store, "--check-lenses") == 2


def test_check_lenses_triaje_deficientes_rc2(fixtures):
    registry, store = fixtures
    _write_registry(
        registry,
        [_session("TR-1", "triaje", celda={"lentes": ["glm"]})],
    )
    assert _run(registry, store, "--check-lenses") == 2


@pytest.mark.parametrize(
    ("lentes", "expected"),
    [
        ([None, ""], 2),
        (["  ", "x"], 2),
        ([1, 2], 2),
        (["a", "A"], 2),
        (["glm", "deepseek"], 0),
    ],
    ids=["nulos", "espacios", "numeros", "duplicado-casefold", "dos-distintas"],
)
def test_check_lenses_solo_cuenta_lentes_identificables(fixtures, lentes, expected):
    """c-04 (CO-69 ronda 6): ``str(item)`` contaba None/numeros como lentes.

    Solo un ``str`` no vacio tras ``strip()`` es una lente; ``None``, ``""``,
    ``"  "``, numeros y objetos no cuentan, y dos formas ``casefold`` iguales
    son la misma lente.
    """
    registry, store = fixtures
    _write_registry(registry, [_session("IM-1", celda={"lentes": lentes})])
    assert _run(registry, store, "--check-lenses") == expected


def test_check_cutoff_previa_exenta_rc0(fixtures):
    registry, store = fixtures
    _write_registry(
        registry,
        [
            _session("IM-old", started="2026-11-09T23:59:00+01:00"),
            _session("IM-new", celda=_cell()),
        ],
    )
    assert _run(registry, store, "--check-cutoff") == 0


@pytest.mark.parametrize(
    "started",
    [20261109, date(2026, 11, 9)],
    ids=["entero-json", "objeto-date"],
)
def test_sessions_for_measure_fecha_no_textual_se_mide(started):
    """CO-69 ronda 8: ``started`` no textual no excluye la sesion de la medicion.

    Solo un texto puede conceder la exencion de fecha. ``str(20261109)`` da
    "20261109" (ISO basico aceptado desde 3.11) y el ``date`` reproduce la misma
    clase en 3.10; ambos deben medirse.
    """
    session = _session("IM-1", started=started)
    assert checker._sessions_for_measure([session], "2026-11-10") == [session]
    old_text = _session("IM-old", started="2026-11-09T10:00:00+01:00")
    assert checker._sessions_for_measure([old_text], "2026-11-10") == []


@pytest.mark.parametrize(
    "started",
    [20261109, date(2026, 11, 9)],
    ids=["entero-json", "objeto-date"],
)
def test_check_cutoff_fecha_no_textual_no_es_previa(started):
    """CO-69 ronda 8: ``started`` no textual no cuenta como previa al corte.

    Se llama a ``check_cutoff`` directamente porque un ``date`` no es
    serializable a JSON; el entero cubre la ruta del registry y el ``date`` la
    misma clase en Python 3.10 (su ``str`` ya es ISO valido).
    """
    session = _session("IM-1", started=started)
    assert checker.check_cutoff([session], "2026-11-10") == 3


def test_check_im_no_mide_sesion_previa_rc0(fixtures):
    registry, store = fixtures
    _write_registry(
        registry,
        [
            _session("IM-old", started="2026-11-09T23:59:00+01:00"),
            _session("IM-new", celda=_cell()),
        ],
    )
    assert _run(registry, store, "--check-im") == 0


def test_check_im_violacion_posterior_rc2(fixtures):
    registry, store = fixtures
    _write_registry(registry, [_session("IM-1", celda={"builder": "codex"})])
    assert _run(registry, store, "--check-im") == 2


def test_check_pairing_hijo_propio_rc0(fixtures):
    registry, store = fixtures
    _write_registry(registry, [_session("IM-1", celda=_cell())])
    _write_store(
        store,
        [
            {
                "thread_id": "thread:delegated-task:one",
                "payload": {
                    "lineage": {
                        "parentThreadId": "mcp:IM-1",
                        "relationshipToParent": "subagent",
                    }
                },
            }
        ],
    )
    assert _run(registry, store, "--check-pairing") == 0


def test_check_pairing_hijo_ajeno_rc2(fixtures):
    registry, store = fixtures
    _write_registry(registry, [_session("IM-1", celda=_cell())])
    _write_store(
        store,
        [
            {
                "thread_id": "thread:delegated-task:one",
                "payload": {
                    "lineage": {
                        "parentThreadId": "mcp:OTHER",
                        "relationshipToParent": "subagent",
                    }
                },
            }
        ],
    )
    assert _run(registry, store, "--check-pairing") == 2


def test_check_pairing_sin_parent_no_medido(fixtures):
    registry, store = fixtures
    _write_registry(registry, [_session("IM-1", celda=_cell())])
    _write_store(store, [{"thread_id": "thread:delegated-task:one", "payload": {}}])
    assert _run(registry, store, "--check-pairing") == 3


@pytest.mark.parametrize(
    "lineage",
    [
        {"parentThreadId": "mcp:IM-1"},
        {"parentThreadId": "mcp:IM-1", "relationshipToParent": "root"},
    ],
    ids=["ausente", "distinto"],
)
def test_check_pairing_relationship_no_medido(fixtures, lineage):
    """c-12: sin ``relationshipToParent`` o con valor distinto -> NO MEDIDO.

    El almacen real lo guarda en el 100 % de los hijos delegados (583/583); su
    ausencia no es una violacion del emparejamiento, es falta de dato.
    """
    registry, store = fixtures
    _write_registry(registry, [_session("IM-1", celda=_cell())])
    _write_store(
        store,
        [{"thread_id": "thread:delegated-task:one", "payload": {"lineage": lineage}}],
    )
    assert _run(registry, store, "--check-pairing") == 3


def test_check_pairing_hijo_ausente_rc2(fixtures):
    registry, store = fixtures
    _write_registry(registry, [_session("IM-1", celda=_cell())])
    assert _run(registry, store, "--check-pairing") == 2


def test_check_pairing_builder_sin_prefijo_no_medido(fixtures):
    registry, store = fixtures
    _write_registry(
        registry,
        [_session("IM-1", celda={"builder": "codex luna"})],
    )
    assert _run(registry, store, "--check-pairing") == 3


def test_check_pairing_builder_dict_thread_sin_prefijo_no_medido(fixtures):
    """c-12 (CO-69 ronda 5): el prefijo exigido se mide tambien con builder dict.

    Sin el guard ``startswith("thread:delegated-task:")`` el hijo se buscaria
    por ``mcp:...`` y el resultado seria un veredicto (rc 2) en vez de NO
    MEDIDO (rc 3), que es lo que el contrato pide cuando la celda no declara un
    hilo delegado medible.
    """
    registry, store = fixtures
    _write_registry(
        registry,
        [
            _session(
                "IM-1",
                celda={
                    "revisor": "nan",
                    "builder": {
                        "name": "codex luna",
                        "threadId": "mcp:no-delegado",
                    },
                },
            )
        ],
    )
    assert _run(registry, store, "--check-pairing") == 3


def test_check_pairing_builder_dict_thread_no_textual_no_medido(fixtures):
    """Barrido c-12 (CO-69 ronda 7): un threadId no textual no es hijo medible.

    Antes ``_child_id`` devolvia el valor del dict tal cual; un entero hacia
    fallar ``startswith`` con un AttributeError que ``_run_mode`` no captura.
    Ahora no hay dato medible: NO MEDIDO.
    """
    registry, store = fixtures
    _write_registry(
        registry,
        [
            _session(
                "IM-1",
                celda={
                    "revisor": "nan",
                    "builder": {"name": "codex luna", "threadId": 123},
                },
            )
        ],
    )
    assert _run(registry, store, "--check-pairing") == 3


def test_im_vivos_settled_at_entero_no_medido(fixtures):
    """CO-69 ronda 9: ``settledAt`` entero no puede ocultar un IM vivo.

    ``str(20261110)`` es ISO basico (aceptado desde 3.11) y ``settled()`` daba
    True; con 3 IM ACTIVA y uno "asentado" por ese dato el tope daba rc 0. Ahora
    el dato no textual es NO MEDIDO (rc 3), nunca verde.
    """
    registry, store = fixtures
    _three_ims(registry)
    _write_store(
        store,
        [
            {
                "thread_id": "mcp:IM-0",
                "payload": {"settledAt": 20261110},
            }
        ],
    )
    assert _run(registry, store, "--check-im-vivos") == 3


@pytest.mark.parametrize(
    "payload",
    [
        {"settledAt": 20261110},
        {"settledAt": date(2026, 11, 10)},
        {"settledAt": "2026-11-10T10:00:00Z", "unsettledAt": 20261110},
        {"settledAt": "2026-11-10T10:00:00Z", "unsettledAt": date(2026, 11, 10)},
    ],
    ids=[
        "settled-entero",
        "settled-date",
        "unsettled-entero",
        "unsettled-date",
    ],
)
def test_settled_fecha_no_textual_no_medido(fixtures, monkeypatch, payload):
    """CO-69 ronda 9: fechas de asentamiento no textuales -> MeasurementError.

    El ``date`` cubre la misma clase en Python 3.10 (su ``str`` ya es ISO valido),
    donde el entero no llega a parsear.
    """
    _, store = fixtures
    _write_store(store, [{"thread_id": "t", "payload": {}}])
    connection, _, settled = checker._store_lookup(store)
    try:
        monkeypatch.setattr(checker, "_payload", lambda row: payload)
        with pytest.raises(checker.MeasurementError):
            settled("t")
    finally:
        connection.close()


def test_store_lookup_settled_fechas_reales(fixtures):
    _, store = fixtures
    _write_store(
        store,
        [
            {"thread_id": "settled", "payload": {"settledAt": "2026-11-10T11:22:00Z"}},
            {
                "thread_id": "unsettled",
                "payload": {
                    "settledAt": "2026-11-10T11:22:00Z",
                    "unsettledAt": "2026-11-10T11:23:00Z",
                },
            },
            {
                "thread_id": "reset-settled",
                "payload": {
                    "settledAt": "2026-11-10T11:24:00Z",
                    "unsettledAt": "2026-11-10T11:23:00Z",
                },
            },
            {"thread_id": "live", "payload": {}},
        ],
    )
    connection, _, settled = checker._store_lookup(store)
    try:
        assert settled("settled") is True
        assert settled("unsettled") is False
        assert settled("reset-settled") is True
        assert settled("live") is False
    finally:
        connection.close()


def test_store_lookup_settled_deleted_y_status_legacy(fixtures):
    _, store = fixtures
    _write_store(
        store,
        [
            {
                "thread_id": "deleted",
                "deleted_at": "2026-11-10T11:22:00Z",
                "payload": {},
            },
            {"thread_id": "status", "payload": {"status": "settled"}},
        ],
    )
    connection, _, settled = checker._store_lookup(store)
    try:
        assert settled("deleted") is True
        assert settled("status") is True
    finally:
        connection.close()


def test_check_pairing_consulta_sqlite_error_no_medido(fixtures, monkeypatch):
    registry, store = fixtures
    _write_registry(registry, [_session("IM-1", celda=_cell())])

    def fail(*args):
        raise sqlite3.OperationalError("consulta rota")

    monkeypatch.setattr(checker, "_thread_row", fail)
    assert _run(registry, store, "--check-pairing") == 3


def _three_ims(registry):
    _write_registry(
        registry,
        [
            _session(f"IM-{i}", celda=_cell(f"thread:delegated-task:{i}"))
            for i in range(3)
        ],
    )


def test_im_vivos_tres_rc_no_cero(fixtures):
    registry, store = fixtures
    _three_ims(registry)
    assert _run(registry, store, "--check-im-vivos") == 2


def test_im_vivos_dos_rc0(fixtures):
    registry, store = fixtures
    _write_registry(
        registry,
        [
            _session(f"IM-{i}", celda=_cell(f"thread:delegated-task:{i}"))
            for i in range(2)
        ],
    )
    assert _run(registry, store, "--check-im-vivos") == 0


def test_im_vivos_descuenta_hilo_settled_real_rc0(fixtures):
    registry, store = fixtures
    _write_registry(
        registry,
        [_session(f"IM-{index}") for index in range(3)],
    )
    _write_store(
        store,
        [
            {
                "thread_id": "mcp:IM-0",
                "payload": {"settledAt": "2026-11-10T11:22:00Z"},
            }
        ],
    )
    assert _run(registry, store, "--check-im-vivos") == 0


def test_im_cuentas_misma_cuenta_rc_no_cero(fixtures):
    registry, store = fixtures
    sessions = [
        _session(f"IM-{i}", celda=_cell(f"thread:delegated-task:{i}")) for i in range(2)
    ]
    _write_registry(registry, sessions)
    _write_store(
        store,
        [
            {
                "thread_id": f"thread:delegated-task:{i}",
                "account": "codex-same",
                "payload": {"modelSelection": {"model": f"model-{i}"}},
            }
            for i in range(2)
        ],
    )
    assert _run(registry, store, "--check-im-cuentas") == 2


def test_im_cuentas_distintas_rc0(fixtures):
    registry, store = fixtures
    _write_registry(
        registry,
        [
            _session(f"IM-{i}", celda=_cell(f"thread:delegated-task:{i}"))
            for i in range(2)
        ],
    )
    _write_store(
        store,
        [
            {
                "thread_id": f"thread:delegated-task:{i}",
                "account": f"codex-{i}",
                "payload": {},
            }
            for i in range(2)
        ],
    )
    assert _run(registry, store, "--check-im-cuentas") == 0


def test_im_cuentas_builder_dict_sin_prefijo_no_medido(fixtures):
    """c-17 (CO-69 ronda 7): sin prefijo delegated-task la cuenta no se mide.

    ``check_im_cuentas`` usaba ``_child_id`` sin exigir el prefijo que si exige
    ``check_pairing``: dos IM con ``builder.threadId = "mcp:..."`` y cuentas
    distintas daban rc 0 sin ser hijos delegated-task. Ahora es NO MEDIDO.
    """
    registry, store = fixtures
    _write_registry(
        registry,
        [
            _session(
                f"IM-{i}",
                celda={
                    "revisor": "nan",
                    "builder": {
                        "name": "codex luna",
                        "threadId": f"mcp:otro-{i}",
                    },
                },
            )
            for i in range(2)
        ],
    )
    _write_store(
        store,
        [
            {
                "thread_id": f"mcp:otro-{i}",
                "account": f"codex-{i}",
                "payload": {},
            }
            for i in range(2)
        ],
    )
    assert _run(registry, store, "--check-im-cuentas") == 3


def test_im_status_settled_en_registry_no_es_vivo(fixtures):
    registry, store = fixtures
    _write_registry(
        registry,
        [
            _session("IM-109", status="settled", celda=_cell()),
            _session("IM-110", status="ASENTADA: done", celda=_cell()),
        ],
    )
    assert _run(registry, store, "--check-im-vivos") == 0


def test_is_im_vivo_vocabulario_real():
    dead = [
        "SETTLED (hilo completed y asentado ...)",
        "settled",
        "RELEVADA por IM-8 / NO_REABRIR",
        "CERRADA, sin trabajo",
        "COMPLETADA e INTEGRADA en la rama del vuelo",
        "ENTREGADO, SIN INTEGRAR",
        "ASENTADA: ...",
        "ASENTADA (...)",
        "FALLIDA (contexto agotado)",
    ]
    sessions = [
        _session(f"dead-{index}", status=status) for index, status in enumerate(dead)
    ]
    sessions += [
        _session("live-1", status="ACTIVA"),
        _session("live-2", status="ACTIVA (ACK medido ... )"),
    ]
    live = checker.live_ims(sessions, lambda thread_id: False)
    assert [session["code"] for session in live] == ["live-1", "live-2"]


def test_check_cutoff_violation_guard_regression(fixtures, monkeypatch):
    registry, store = fixtures
    sessions = [
        _session("old", started="2026-11-09T23:59:00+01:00"),
        _session("new", celda=_cell()),
    ]
    _write_registry(registry, sessions)
    monkeypatch.setattr(checker, "_sessions_for_measure", lambda value, cutoff: value)
    assert _run(registry, store, "--check-cutoff") == 2


def test_im_vivos_ignora_orquestadora_sin_started(fixtures):
    registry, store = fixtures
    _write_registry(
        registry,
        [
            _session(
                "OR-5",
                role="orquestadora",
                status="DESACTIVADA (sin trabajo)",
                started=None,
            ),
            _session("IM-111", celda=_cell()),
        ],
    )
    assert _run(registry, store, "--check-im-vivos") == 0


def test_started_ausente_en_im_y_tr_se_mide_fail_closed(fixtures):
    registry, store = fixtures
    _write_registry(
        registry,
        [
            _session("IM-1", started=None),
            _session(
                "TR-1",
                role="triaje",
                started=None,
                celda={"triador": "gemma4", "revisor": "glm5.3-flash"},
            ),
        ],
    )
    assert _run(registry, store, "--check-im") == 2
    _write_registry(
        registry,
        [
            _session("IM-1", started=None, celda=_cell()),
            _session(
                "TR-1",
                role="triaje",
                started=None,
                celda={"triador": "gemma4", "revisor": "glm5.3-flash"},
            ),
        ],
    )
    assert _run(registry, store, "--check-im") == 0


def test_registro_vivo_solo_lectura_mide_rc_distinto_de_3():
    candidates = []
    flight_dir = os.environ.get("FLIGHT_DIR")
    if flight_dir:
        candidates.append(Path(flight_dir) / "session_registry.json")
    project_root = os.environ.get("AGENT_PROJECT_ROOT")
    if project_root:
        candidates.extend(
            (Path(project_root) / ".agent" / "runtime").rglob("session_registry.json")
        )
    registry = next((path for path in candidates if path.is_file()), None)
    if registry is None:
        pytest.skip("no hay session_registry.json vivo disponible")
    store = Path(
        os.environ.get(
            "T3_STATE_DB", Path.home() / ".t3" / "userdata" / "statev2.sqlite"
        )
    )
    if not store.is_file():
        pytest.skip("no hay statev2.sqlite vivo disponible")
    before = hashlib.sha256(registry.read_bytes()).digest()
    assert _run(registry, store, "--check-im-vivos") != 3
    assert _run(registry, store, "--check-cutoff") != 3
    assert hashlib.sha256(registry.read_bytes()).digest() == before


def test_policy_declara_comprobador_wired(monkeypatch, tmp_path):
    """Before: la politica y el detector pueden divergir del cableado real.
    During: verifica la politica, la arista productiva y la carga ejecutada.
    After: conserva las tres evidencias de cableado de WOT-2026-440g.
    """
    from scripts.check_guard_wiring import _load_policy, wiring_edges
    from scripts.flight import flight_stall_check

    root = Path(__file__).resolve().parents[2]
    policy_path = root / "scripts" / "guard_wiring_policy.yaml"
    policy = _load_policy(policy_path)
    assert "check_cell_conformance" not in policy["wired_via"], (
        "la politica vuelve a declarar un cableado obsoleto"
    )
    assert "check_cell_conformance" not in policy["known_unwired"], (
        "la politica declara el comprobador como no cableado"
    )

    edges = wiring_edges(root, policy)
    assert "scripts/flight/registry_ops.py" in edges.get(
        "check_cell_conformance", set()
    ), "el cableado real ya no alcanza registry_ops.py"

    registry = tmp_path / "registry.json"
    store = tmp_path / "state.sqlite"
    _write_registry(registry, [])
    _write_store(store, [])
    monkeypatch.setattr(flight_stall_check, "_CELL_CHECKER", None)
    monkeypatch.setattr(
        flight_stall_check,
        "CFG",
        type("Config", (), {"registry": registry, "store": store})(),
    )
    monkeypatch.setitem(sys.modules, "check_cell_conformance", checker)

    flight_stall_check.check_hueco_puestos({}, {})
    loaded = flight_stall_check._CELL_CHECKER
    assert loaded is not None, "flight_stall_check no cargo el comprobador"
    assert Path(loaded.__file__).resolve() == (
        root / "scripts" / "flight" / "check_cell_conformance.py"
    ), "flight_stall_check cargo un comprobador fuera de la raiz"


def test_c09_canon_pilares_declara_cuatro_filas():
    path = (
        Path(__file__).parents[2] / ".agent" / "rules" / "common" / "vuelo_pilares.md"
    )
    lines = [
        line
        for line in path.read_text(encoding="utf-8").splitlines()
        if re.match(r"^. P3[0456] ", line)
    ]
    assert len(lines) == 4
    assert all("check_cell_conformance" in line for line in lines)
    # CO-69 (WOT-2026-161l): las cuatro filas conservan las SIETE celdas de la
    # tabla y ninguna vacia; el mutante que borra una celda (p.ej. la columna
    # `fuente larga`) hace caer esta asercion.
    for line in lines:
        cells = line.strip().split("|")[1:-1]
        assert len(cells) in (7, 8), f"fila con {len(cells)} celdas: {line[:24]}"
        assert all(cell.strip() for cell in cells), f"celda vacia en: {line[:24]}"


def test_contract_error_is_explicit_registry_error():
    from scripts.flight import registry_ops

    with pytest.raises(registry_ops.RegistryError) as caught:
        registry_ops._parse_json_field("{", "celda", dict)
    assert caught.value.code == registry_ops.RC_INVALID


def _r3_hashed_session(
    tmp_path,
    kind,
    agents,
    *,
    planned_lenses=None,
    planned_motive=None,
    expected_rc=0,
    started="2026-11-24T10:00:00+01:00",
):
    """Produce una sesion hashada mediante el CLI productivo de altas."""
    from scripts.flight import registry_ops

    tmp_path.mkdir(parents=True, exist_ok=True)
    registry = tmp_path / f"{kind}-registry.json"
    roster = tmp_path / f"{kind}-roster.json"
    ledger = tmp_path / f"{kind}-ledger.jsonl"
    _write_registry(registry, [])
    roster.write_text(
        json.dumps({"active_roles": {"orquestador": {"estado": "ACTIVO"}}}),
        encoding="utf-8",
    )
    args = [
        "alta",
        "--registry",
        str(registry),
        "--roster",
        str(roster),
        "--agents-json",
        str(agents),
        "--code",
        f"R3-{kind}",
        "--role",
        "implantacion" if kind == "im" else "triaje",
        "--slot",
        kind,
        "--thread-id",
        f"thread-{kind}",
        "--started",
        started,
        "--status",
        "ACTIVA",
        "--by",
        "test",
        "--reason",
        "r3",
        "--orden-message-id",
        "9c01c011-e0c0-414e-87a7-df5b5c02f32c",
        "--motivo",
        "alta r3",
        *(["--ticket", "WOT-2026-111a"] if kind == "im" else []),
        "--celda-de",
        kind,
        *(
            ["--lentes-previstas", json.dumps(planned_lenses)]
            if planned_lenses is not None
            else []
        ),
        "--ledger",
        str(ledger),
        "--apply",
    ]
    if planned_motive is not None:
        args[-1:-1] = ["--lentes-previstas-motivo", planned_motive]
    before = registry.read_bytes()
    assert registry_ops.main(args) == expected_rc
    if expected_rc:
        assert registry.read_bytes() == before
        assert not ledger.exists()
        return registry, None
    return registry, json.loads(registry.read_text(encoding="utf-8"))["sessions"][0]


def test_229y_y06_alta_nueva_sin_v1(tmp_path):
    """Before: el alta productiva resuelve una IM con el panel actualizado.
    During: crea la sesion hashada por la linea de ordenes y mide su registro.
    After: la celda no tiene v1, el recibo tiene dos puestos y check-im pasa.
    """
    agents = tmp_path / "agents.json"
    _write_agents(agents)
    registry, session = _r3_hashed_session(tmp_path, "im", agents)
    cell = session["celda"]
    posts = session["celda_asignacion"]["resolucion"]["puestos"]
    assert "v1" not in cell, f"y-06: celda={cell!r}"
    assert set(posts) == {"im.builder", "im.revisor"}, f"y-06: puestos={posts!r}"
    result = _run_new(registry, tmp_path / "store.sqlite", agents, "--check-im")
    assert result == 0, f"y-06: result={result}"


def _229y_y07_old_receipt(tmp_path, agents, kind="im"):
    """Before: una alta hashada actual no contiene el puesto retirado.
    During: anade al recibo IM el puesto v1 y cambia el hash del panel.
    After: devuelve una copia de recibo viejo aislada del registro productivo.
    """
    _registry, current = _r3_hashed_session(tmp_path, kind, agents)
    old = json.loads(json.dumps(current))
    receipt = old["celda_asignacion"]
    posts = receipt["resolucion"]["puestos"]
    if kind == "im":
        builder = posts["im.builder"]
        posts["im.v1"] = json.loads(json.dumps(builder))
        old["celda"]["v1"] = f"{builder['familia']} {builder['model']}"
    else:
        builder = posts["tr.triador"]
        posts["im.v1"] = json.loads(json.dumps(builder))
    current_hash = receipt["hash"]
    replacement = "0" * 16 if current_hash != "0" * 16 else "1" * 16
    assert replacement != current_hash, f"y-07: hash={current_hash!r}"
    receipt["hash"] = replacement
    old_registry = tmp_path / f"old-{kind}-registry.json"
    _write_registry(old_registry, [old])
    return old_registry, old


@pytest.mark.parametrize(
    "case",
    [
        "conforme",
        "v1_distinto",
        "v1_sin_recibo",
        "recibo_sin_v1",
        "recibo_incompleto",
        "recibo_tr",
    ],
    ids=[
        "conforme",
        "v1_distinto",
        "v1_sin_recibo",
        "recibo_sin_v1",
        "recibo_incompleto",
        "recibo_tr",
    ],
)
def test_229y_y07_recibo_viejo(case, tmp_path):
    """Before: un recibo viejo conserva im.v1 y su celda correspondiente.
    During: cambia una parte del recibo, de la celda o el tipo de alta.
    After: solo el recibo viejo intacto de IM devuelve conformidad.
    """
    agents = tmp_path / "agents.json"
    _write_agents(agents)
    kind = "tr" if case == "recibo_tr" else "im"
    registry, session = _229y_y07_old_receipt(tmp_path / case, agents, kind)
    if case == "v1_distinto":
        session["celda"]["v1"] = "familia modelo distinto"
    elif case == "v1_sin_recibo":
        session["celda_asignacion"]["resolucion"]["puestos"].pop("im.v1")
    elif case == "recibo_sin_v1":
        session["celda"].pop("v1")
    elif case == "recibo_incompleto":
        session["celda_asignacion"]["resolucion"]["puestos"]["im.v1"].pop("orden")
    _write_registry(registry, [session])
    flag = "--check-tr" if kind == "tr" else "--check-im"
    result = _run_new(registry, tmp_path / f"store-{case}.sqlite", agents, flag)
    expected = 0 if case == "conforme" else 2
    assert result == expected, f"y-07: case={case!r}, result={result}"


def test_m05_hashed_and_legacy_sessions_are_measured_from_frozen_resolution(tmp_path):
    """Before: altas hashadas y legacy comparten el checker. During: mide IM/TR. After: vigente, vieja y legacy pasan."""
    agents = tmp_path / "agents.json"
    _write_agents(agents)
    for kind in ("im", "tr"):
        registry, current = _r3_hashed_session(tmp_path, kind, agents)
        assert (
            _run_new(registry, tmp_path / "store.sqlite", agents, f"--check-{kind}")
            == 0
        )
        old_agents = tmp_path / f"{kind}-old.json"
        old_agents.write_bytes(agents.read_bytes())
        changed = json.loads(old_agents.read_text(encoding="utf-8"))
        candidate = _first_candidate(
            changed["asignaciones"]["im.revisor"]["candidatos"],
            lambda item: (
                item.get("tipo") == "t3_session"
                and item.get("familia") == "claude"
                and item.get("cuenta") == "alvarovans"
            ),
        )
        candidate["model"] = "gemini-old-declaration"
        old_agents.write_text(json.dumps(changed), encoding="utf-8")
        old_registry = tmp_path / f"{kind}-old-registry.json"
        _write_registry(old_registry, [current])
        assert (
            _run_new(
                old_registry,
                tmp_path / "store-old.sqlite",
                old_agents,
                f"--check-{kind}",
            )
            == 0
        )
        legacy_registry = tmp_path / f"{kind}-legacy-registry.json"
        legacy = _session(
            f"legacy-{kind}",
            role="implantacion" if kind == "im" else "triaje",
            started="2026-11-23T10:00:00+01:00",
            celda=_cell()
            if kind == "im"
            else {"triador": "nan/gemma4", "revisor": "mimo-v2.6-flash"},
        )
        post_cutoff = _session(
            f"legacy-new-{kind}",
            role=legacy["role"],
            started="2026-11-24T10:00:00+01:00",
            celda=legacy["celda"],
        )
        _write_registry(legacy_registry, [legacy, post_cutoff])
        assert (
            _run_new(
                legacy_registry,
                tmp_path / f"store-legacy-{kind}.sqlite",
                agents,
                f"--check-{kind}",
            )
            == 0
        )


def test_m05_hashed_negative_cases_fail_closed(tmp_path):
    """Before: el recibo protege la alta. During: muta celda, fuente y recibo. After: cada dano devuelve violacion."""
    agents = tmp_path / "agents.json"
    _write_agents(agents)
    registry, session = _r3_hashed_session(tmp_path, "im", agents)
    cases = []
    broken_cell = json.loads(json.dumps(session))
    broken_cell["celda"]["v1"] = "otro"
    cases.append(broken_cell)
    malformed = json.loads(json.dumps(session))
    malformed["celda_asignacion"].pop("resolucion")
    cases.append(malformed)
    changed_resolution = json.loads(json.dumps(session))
    changed_resolution["celda_asignacion"]["resolucion"]["puestos"]["im.revisor"][
        "model"
    ] = "otro"
    cases.append(changed_resolution)
    unreadable = tmp_path / "unreadable.json"
    unreadable.write_text("no es json", encoding="utf-8")
    for index, candidate in enumerate(cases):
        candidate_registry = tmp_path / f"broken-{index}.json"
        _write_registry(candidate_registry, [candidate])
        assert (
            _run_new(
                candidate_registry,
                tmp_path / f"broken-{index}.sqlite",
                agents,
                "--check-im",
            )
            == 2
        )
    assert (
        _run_new(registry, tmp_path / "unreadable.sqlite", unreadable, "--check-im")
        == 2
    )


def test_m05_hashed_tr_negative_cases_fail_closed(tmp_path):
    """Before: TR tambien conserva un recibo hashado. During: corrompe celda y recibo. After: el modo TR falla cerrado."""
    agents = tmp_path / "agents.json"
    _write_agents(agents)
    _registry, session = _r3_hashed_session(tmp_path, "tr", agents)
    broken_cell = json.loads(json.dumps(session))
    broken_cell["celda"]["revisor"] = "otro"
    malformed = json.loads(json.dumps(session))
    malformed["celda_asignacion"].pop("hash")
    for index, candidate in enumerate((broken_cell, malformed)):
        candidate_registry = tmp_path / f"broken-tr-{index}.json"
        _write_registry(candidate_registry, [candidate])
        assert (
            _run_new(
                candidate_registry,
                tmp_path / f"broken-tr-{index}.sqlite",
                agents,
                "--check-tr",
            )
            == 2
        )


def test_m05_hashed_tr_rejects_stale_and_inverted_lens_order(tmp_path, capsys):
    """Before: TR accepts only the current ordered pair.

    During: submit the stale pair and then the derived pair in reverse order.
    After: both calls reject before writing the registry or ledger.
    """
    agents = tmp_path / "agents.json"
    _write_agents(agents)
    document = json.loads(agents.read_text(encoding="utf-8"))
    author_candidate = document["asignaciones"]["tr.triador"]["candidatos"][0]
    author_family = author_candidate.get("familia")
    if not author_family:
        author_key = author_candidate["backend_key"]
        author_family = document["ensemble_registry"]["backend_keys"][author_key][
            "family"
        ]
    current_pair = _expected_lens_pair(document, author_family)
    stale_pair = [
        "opencode|nan/mimo-v2.6-flash",
        "opencode|nan/glm5.3-flash",
    ]
    _r3_hashed_session(
        tmp_path / "stale",
        "tr",
        agents,
        planned_lenses=stale_pair,
        expected_rc=2,
    )
    assert "dos primeras elegibles" in capsys.readouterr().err

    _r3_hashed_session(
        tmp_path / "inverted",
        "tr",
        agents,
        planned_lenses=[current_pair[1], current_pair[0]],
        planned_motive="gate",
        expected_rc=0,
    )
    assert "debe conservar el orden de la escalera" not in capsys.readouterr().err


def test_mutation_compare_against_current_hash_breaks_old_session(tmp_path):
    """Before: el control real usa el hash guardado. During: muta copia a exigir hash actual. After: el mutante rechaza la sesion vieja."""
    agents = tmp_path / "agents.json"
    _write_agents(agents)
    registry, _session_value = _r3_hashed_session(tmp_path, "im", agents)
    changed = json.loads(agents.read_text(encoding="utf-8"))
    candidate = _first_candidate(
        changed["asignaciones"]["im.revisor"]["candidatos"],
        lambda item: (
            item.get("tipo") == "t3_session"
            and item.get("familia") == "claude"
            and item.get("cuenta") == "alvarovans"
        ),
    )
    candidate["model"] = "mutated-model"
    agents.write_text(json.dumps(changed), encoding="utf-8")
    assert _run_new(registry, tmp_path / "real.sqlite", agents, "--check-im") == 0
    source = Path(checker.__file__).read_text(encoding="utf-8")
    needle = 'if current_hash == receipt["hash"]:'
    assert source.count(needle) == 1
    mutant_path = tmp_path / "check_mutant.py"
    mutant_path.write_text(source.replace(needle, "if True:"), encoding="utf-8")
    spec = __import__("importlib.util").util.spec_from_file_location(
        "checker_mutant", mutant_path
    )
    mutant = __import__("importlib.util").util.module_from_spec(spec)
    spec.loader.exec_module(mutant)
    assert (
        mutant.main(
            ["--registry", str(registry), "--agents-json", str(agents), "--check-im"]
        )
        == 2
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("orden.messageId", "no-es-uuid"),
        ("orden.messageId", ""),
        ("orden.messageId", 7),
        ("orden.messageId", None),
        ("hash", "abc"),
        ("hash", "G" * 16),
        ("motivo", ""),
        ("motivo", "   "),
    ],
    ids=[
        "orden-texto",
        "orden-vacio",
        "orden-int",
        "orden-null",
        "hash-corto",
        "hash-no-hex",
        "motivo-vacio",
        "motivo-espacios",
    ],
)
def test_hashed_receipt_fields_fail_closed_for_im_and_main(tmp_path, field, value):
    """Before: el recibo hashado puede venir corrupto. During: altera un campo. After: check_im y CLI devuelven rc 2."""
    agents = tmp_path / "agents.json"
    _write_agents(agents)
    _registry, session = _r3_hashed_session(tmp_path, "im", agents)
    candidate = json.loads(json.dumps(session))
    if field == "orden.messageId":
        candidate["celda_asignacion"]["orden"]["messageId"] = value
    else:
        candidate["celda_asignacion"][field] = value
    assert checker.check_im([candidate], "2026-11-24", agents_json=agents) == 2
    registry = tmp_path / f"invalid-{field.replace('.', '-')}-{value!s}.json"
    _write_registry(registry, [candidate])
    assert (
        _run_new(registry, tmp_path / f"store-{value!s}.sqlite", agents, "--check-im")
        == 2
    )


def test_hashed_receipt_valid_order_hash_and_reason_remains_conformant(tmp_path):
    """Before: una alta productiva contiene recibo valido. During: mide directo y por CLI. After: ambos devuelven rc 0."""
    agents = tmp_path / "agents.json"
    _write_agents(agents)
    registry, session = _r3_hashed_session(tmp_path, "im", agents)
    assert checker.check_im([session], "2026-11-24", agents_json=agents) == 0
    assert _run_new(registry, tmp_path / "valid.sqlite", agents, "--check-im") == 0


def test_mutation_receipt_orden_not_validated_accepts_non_uuid(tmp_path):
    """Before: el checker real rechaza orden no UUID. During: copia sin esa validacion. After: el mutante acepta y el real rechaza."""
    agents = tmp_path / "agents.json"
    _write_agents(agents)
    _registry, session = _r3_hashed_session(tmp_path, "im", agents)
    candidate = json.loads(json.dumps(session))
    candidate["celda_asignacion"]["orden"]["messageId"] = "no-es-uuid"
    registry = tmp_path / "mutation-registry.json"
    _write_registry(registry, [candidate])
    assert _run_new(registry, tmp_path / "real.sqlite", agents, "--check-im") == 2
    source = Path(checker.__file__).read_text(encoding="utf-8")
    needle = (
        "if not isinstance(order_id, str) or not resolver.UUID_RE.fullmatch(order_id):"
    )
    assert source.count(needle) == 1
    mutant_path = tmp_path / "checker_order_mutant.py"
    mutant_path.write_text(source.replace(needle, "if False:"), encoding="utf-8")
    (tmp_path / "resolver_asignacion.py").write_text(
        Path(checker.__file__)
        .with_name("resolver_asignacion.py")
        .read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    mutant = _load_checker_from(mutant_path, "checker_order_mutant")
    assert mutant.check_im([candidate], "2026-11-24", agents_json=agents) == 0
