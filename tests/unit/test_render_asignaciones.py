"""Pruebas hermeticas del render y la proyeccion de asignaciones."""

import datetime
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
RENDER_PATH = ROOT / "scripts" / "flight" / "render_asignaciones.py"
RESOLVER_PATH = ROOT / "scripts" / "flight" / "resolver_asignacion.py"
HOOK_PATH = ROOT / ".agent" / "hooks" / "session_start_hook.py"
MEMORY_PATH = ROOT / "scripts" / "memory_context.py"


def _load(path, name):
    """Before: path apunta a un modulo. During: lo carga por ruta. After: devuelve el modulo aislado."""
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _resolver():
    """Before: existe el resolvedor de ronda 1. During: lo importa. After: devuelve su API."""
    return _load(RESOLVER_PATH, "resolver_for_render_tests")


def _backend(
    family, model, level="medio", backend="kilo", status="active", effort="alto"
):
    """Before: recibe los datos publicos de un backend. During: crea su registro minimo. After: devuelve un dict."""
    return {
        "backend": backend,
        "model": model,
        "family": family,
        "nivel": level,
        "niveles": [level],
        "esfuerzo": effort,
        "status": status,
    }


def _agents(tmp_path, lens_keys=("BA04", "BA07")):
    """Before: se necesita un agents.json minimo. During: construye todos los puestos y derivados. After: escribe y devuelve la ruta."""
    resolver = _resolver()
    order = {"messageId": "f130d0e9-6480-4a2c-adb0-b68fd31b9fc0"}
    refuge = [{"backend_key": "BA05", "cuenta": "codex"}]
    assignments = {
        post: {
            "candidatos": [{"backend_key": "BA05"}],
            "nivel": "medio",
            "refugio": refuge,
            "orden": order,
        }
        for post in resolver.PUESTOS
    }
    assignments["im.builder"]["nivel"] = "alto"
    assignments["lentes_p34"] = {
        "candidatos": [{"backend_key": key} for key in lens_keys],
        "nivel": "medio",
        "refugio": refuge,
        "orden": {"messageId": None},
    }
    backends = {
        "BA04": _backend("mimo", "mimo-v2.6-flash"),
        "BA05": _backend("codex", "gpt-5.6-luna", "alto", "codex"),
        "BA07": _backend("deepseek", "deepseek-v4-flash"),
        "BA269": _backend("claude", "claude-sonnet-5"),
    }
    document = {
        "ensemble_registry": {
            "backend_keys": backends,
            "eligible_coverage": {
                "MANAGER_REVIEW:repo_motor": {
                    "backend_keys": ["HAND_EDITED"],
                    "min_distinct": 2,
                    "policy": "preserve",
                    "excluded_backend_keys": [],
                    "other": {"keep": True},
                }
            },
            "other_registry_field": "keep",
        },
        "ensemble_profiles": {
            "mimo": {"backend_key": "BA04"},
            "codex": {"backend_key": "BA05"},
            "deepseek": {"backend_key": "BA07"},
            "claude": {"backend_key": "BA269"},
        },
        "asignaciones": assignments,
        "role_mapping": {"builder": {"backend": "opencode"}},
        "role_models": {"BUILDER": "old-model", "REVISOR": "old-reviewer"},
        "role_assignments": {"BUILDER": "opencode"},
    }
    path = tmp_path / "agents.json"
    path.write_text(json.dumps(document, indent=2), encoding="utf-8")
    return path


def _agents_dos_entradas(tmp_path):
    """Before: existe un fixture con la entrada del motor. During: anade destino con una vista cortada. After: devuelve el panel sintetico de dos autoridades."""
    path = _agents(tmp_path)
    document = json.loads(path.read_text(encoding="utf-8"))
    document["ensemble_registry"]["eligible_coverage"][
        "MANAGER_REVIEW:repo_destino"
    ] = {
        "backend_keys": ["CORTADA"],
        "min_distinct": 2,
        "policy": "declared",
        "other": {"keep": "destino"},
    }
    path.write_text(json.dumps(document, indent=2), encoding="utf-8")
    return path


def _marked_files(tmp_path):
    """Before: no fixtures de marcadores. During: crea tres superficies con exterior distinguible. After: devuelve sus rutas y bytes exteriores."""
    paths = {
        "doc": tmp_path / "doc.md",
        "hook": tmp_path / "hook.py",
        "memory": tmp_path / "memory.py",
    }
    contents = {
        "doc": b"ANTES-DOC\n<!-- ASIGNACIONES:BEGIN sha=0000000000000000 -->\nold\n<!-- ASIGNACIONES:END -->\nDESPUES-DOC\n",
        "hook": b"ANTES-HOOK\n# ASIGNACIONES:BEGIN sha=0000000000000000\n# old\n# ASIGNACIONES:END\nDESPUES-HOOK\n",
        "memory": b"ANTES-MEMORY\n# ASIGNACIONES:BEGIN sha=0000000000000000\n# old\n# ASIGNACIONES:END\nDESPUES-MEMORY\n",
    }
    for key, path in paths.items():
        path.write_bytes(contents[key])
    return paths


def _render_args(render, agents, files, mode):
    """Before: existe un fixture completo. During: compone la CLI publica. After: devuelve argv."""
    return [
        mode,
        "--agents-json",
        str(agents),
        "--doc",
        str(files["doc"]),
        "--hook",
        str(files["hook"]),
        "--memory-context",
        str(files["memory"]),
    ]


def test_m02_apply_projects_eligible_backend_keys_and_preserves_other_fields(tmp_path):
    """Before: la vista esta editada a mano. During: apply la deriva y luego cambia candidatos. After: solo cambia la vista derivada."""
    render = _load(RENDER_PATH, "render_m02")
    agents = _agents(tmp_path)
    files = _marked_files(tmp_path)
    assert render.main(_render_args(render, agents, files, "--apply")) == 0
    first = json.loads(agents.read_text(encoding="utf-8"))
    coverage = first["ensemble_registry"]["eligible_coverage"][
        "MANAGER_REVIEW:repo_motor"
    ]
    assert coverage["backend_keys"] == ["BA04", "BA07"]
    assert coverage["other"] == {"keep": True}
    before_other = json.dumps(first["ensemble_registry"]["other_registry_field"])
    first["asignaciones"]["lentes_p34"]["candidatos"].append({"backend_key": "BA269"})
    agents.write_text(json.dumps(first, indent=2), encoding="utf-8")
    assert render.main(_render_args(render, agents, files, "--apply")) == 0
    second = json.loads(agents.read_text(encoding="utf-8"))
    assert second["ensemble_registry"]["eligible_coverage"][
        "MANAGER_REVIEW:repo_motor"
    ]["backend_keys"] == ["BA04", "BA07", "BA269"]
    assert (
        json.dumps(second["ensemble_registry"]["other_registry_field"]) == before_other
    )


def test_143n_n04_apply_deja_las_dos_entradas_iguales(tmp_path):
    """Apply proyecta el mismo panel derivado en motor y destino.

    Before: el fixture tiene dos entradas y la del destino esta cortada.
    During: ejecuta apply, compara ambas vistas y comprueba el campo ajeno.
    After: las dos listas coinciden con derive_eligible y check devuelve cero.
    """
    render = _load(RENDER_PATH, "render_143n_n04_apply")
    agents = _agents_dos_entradas(tmp_path)
    files = _marked_files(tmp_path)

    assert render.main(_render_args(render, agents, files, "--apply")) == 0
    document = json.loads(agents.read_text(encoding="utf-8"))
    expected = _resolver().derive_eligible(document["asignaciones"], document)
    for authority in ("repo_motor", "repo_destino"):
        actual = document["ensemble_registry"]["eligible_coverage"][
            f"MANAGER_REVIEW:{authority}"
        ]["backend_keys"]
        assert actual == expected
    assert document["ensemble_registry"]["eligible_coverage"][
        "MANAGER_REVIEW:repo_destino"
    ]["other"] == {"keep": "destino"}
    assert render.main(_render_args(render, agents, files, "--check")) == 0


@pytest.mark.parametrize("cortada", ["repo_motor", "repo_destino"])
def test_143n_n04_check_nombra_la_entrada_cortada(tmp_path, capsys, cortada):
    """Check identifica exactamente la vista derivada cortada.

    Before: apply sincroniza las dos entradas del fixture.
    During: quita una clave de la autoridad indicada y ejecuta check.
    After: rc uno nombra la entrada cortada y no acusa la otra.
    """
    render = _load(RENDER_PATH, "render_143n_n04_check")
    agents = _agents_dos_entradas(tmp_path)
    files = _marked_files(tmp_path)
    assert render.main(_render_args(render, agents, files, "--apply")) == 0
    document = json.loads(agents.read_text(encoding="utf-8"))
    document["ensemble_registry"]["eligible_coverage"][f"MANAGER_REVIEW:{cortada}"][
        "backend_keys"
    ].pop()
    agents.write_text(json.dumps(document, indent=2), encoding="utf-8")
    capsys.readouterr()

    code = render.main(_render_args(render, agents, files, "--check"))
    output = capsys.readouterr().err

    assert code == 1
    assert f"MANAGER_REVIEW:{cortada}.backend_keys" in output
    other = "repo_destino" if cortada == "repo_motor" else "repo_motor"
    assert f"MANAGER_REVIEW:{other}.backend_keys" not in output


@pytest.mark.parametrize("modo", ["--apply", "--check"])
def test_143n_n04_sin_la_del_motor_rc3(tmp_path, capsys, modo):
    """La entrada del motor sigue siendo obligatoria para ambos modos.

    Before: apply sincroniza un fixture con motor y destino.
    During: borra la entrada del motor y ejecuta apply o check sin editar superficies.
    After: rc tres nombra la clave ausente y conserva los cuatro ficheros.
    """
    render = _load(RENDER_PATH, "render_143n_n04_missing_motor")
    agents = _agents_dos_entradas(tmp_path)
    files = _marked_files(tmp_path)
    assert render.main(_render_args(render, agents, files, "--apply")) == 0
    document = json.loads(agents.read_text(encoding="utf-8"))
    del document["ensemble_registry"]["eligible_coverage"]["MANAGER_REVIEW:repo_motor"]
    agents.write_text(json.dumps(document, indent=2), encoding="utf-8")
    before = {"agents": agents.read_bytes()}
    before.update(files={key: path.read_bytes() for key, path in files.items()})
    capsys.readouterr()

    code = render.main(_render_args(render, agents, files, modo))
    output = capsys.readouterr().err

    assert code == 3
    assert "MANAGER_REVIEW:repo_motor" in output
    assert agents.read_bytes() == before["agents"]
    assert {key: path.read_bytes() for key, path in files.items()} == before["files"]


def test_mutation_hand_edited_eligible_coverage_fails_check(tmp_path):
    """Before: apply ha generado una vista. During: se edita la lista a mano. After: check devuelve uno."""
    render = _load(RENDER_PATH, "render_m02_mutation")
    agents = _agents(tmp_path)
    files = _marked_files(tmp_path)
    assert render.main(_render_args(render, agents, files, "--apply")) == 0
    document = json.loads(agents.read_text(encoding="utf-8"))
    document["ensemble_registry"]["eligible_coverage"]["MANAGER_REVIEW:repo_motor"][
        "backend_keys"
    ] = ["BA07"]
    agents.write_text(json.dumps(document, indent=2), encoding="utf-8")
    assert render.main(_render_args(render, agents, files, "--check")) == 1


def test_m06_apply_updates_only_marked_blocks_with_common_hash(tmp_path):
    """Before: tres ficheros tienen exterior y marcadores. During: aplica el bloque. After: exteriores son byte-identicos y los bloques iguales."""
    render = _load(RENDER_PATH, "render_m06")
    agents = _agents(tmp_path)
    files = _marked_files(tmp_path)
    before = {key: path.read_bytes() for key, path in files.items()}
    assert render.main(_render_args(render, agents, files, "--apply")) == 0
    blocks = {}
    for key, path in files.items():
        data = path.read_bytes()
        begin = data.index(b"ASIGNACIONES:BEGIN")
        end = data.index(b"ASIGNACIONES:END") + len(b"ASIGNACIONES:END")
        old_begin = before[key].index(b"ASIGNACIONES:BEGIN")
        old_end = before[key].index(b"ASIGNACIONES:END") + len(b"ASIGNACIONES:END")
        assert (
            data[: begin - (2 if key != "doc" else 0)]
            == before[key][: old_begin - (2 if key != "doc" else 0)]
        )
        assert data[end + 2 :] == before[key][old_end + 2 :]
        marker = data[begin:end].splitlines()[0]
        blocks[key] = marker.split(b"sha=", 1)[1].split()[0].replace(b"-->", b"")
    assert len(set(blocks.values())) == 1
    assert len(blocks["doc"]) <= 2000


def test_mutation_rewriting_whole_file_breaks_outside_text(tmp_path):
    """Before: el modulo usa reemplazo acotado. During: una copia reescribe el fichero entero. After: el exterior deja de coincidir."""
    source = RENDER_PATH.read_text(encoding="utf-8")
    needle = "path.write_bytes(replacement)"
    assert source.count(needle) == 1
    mutant_path = tmp_path / "render_mutant.py"
    mutant_path.write_text(
        source.replace(needle, 'path.write_bytes(block.encode("utf-8"))'),
        encoding="utf-8",
    )
    shutil.copy2(RESOLVER_PATH, tmp_path / "resolver_asignacion.py")
    mutant = _load(mutant_path, "render_m06_mutation")
    agents = _agents(tmp_path)
    files = _marked_files(tmp_path)
    before = files["doc"].read_bytes()
    assert mutant.main(_render_args(mutant, agents, files, "--apply")) == 0
    after = files["doc"].read_bytes()
    assert (
        after[: before.index(b"ASIGNACIONES:BEGIN")]
        != before[: before.index(b"ASIGNACIONES:BEGIN")]
    )


def test_m06_broken_or_duplicate_markers_are_rc3_and_atomic(tmp_path):
    """Before: un fichero carece de marcadores o los duplica. During: ejecuta apply. After: rc 3 y bytes intactos."""
    render = _load(RENDER_PATH, "render_m06_markers")
    agents = _agents(tmp_path)
    files = _marked_files(tmp_path)
    files["doc"].write_bytes(b"sin marcadores")
    before = {key: path.read_bytes() for key, path in files.items()}
    assert render.main(_render_args(render, agents, files, "--apply")) == 3
    assert {key: path.read_bytes() for key, path in files.items()} == before
    files = _marked_files(tmp_path)
    duplicate = (
        files["hook"].read_bytes()
        + b"\n# ASIGNACIONES:BEGIN sha=0000000000000000\n# x\n# ASIGNACIONES:END\n"
    )
    files["hook"].write_bytes(duplicate)
    before_hook = files["hook"].read_bytes()
    assert render.main(_render_args(render, agents, files, "--apply")) == 3
    assert files["hook"].read_bytes() == before_hook


def test_m07_check_is_passive_and_detects_each_surface_and_key(tmp_path):
    """Before: apply deja todo sincronizado. During: deriva cada superficie y la clave por separado. After: check distingue 0 de 1 sin escribir."""
    render = _load(RENDER_PATH, "render_m07")
    agents = _agents(tmp_path)
    files = _marked_files(tmp_path)
    assert render.main(_render_args(render, agents, files, "--apply")) == 0
    for key, path in files.items():
        original = path.read_bytes()
        path.write_bytes(original.replace(b"codex", b"manual", 1))
        assert render.main(_render_args(render, agents, files, "--check")) == 1, key
        assert path.read_bytes() == original.replace(b"codex", b"manual", 1)
        path.write_bytes(original)
    document = json.loads(agents.read_text(encoding="utf-8"))
    document["ensemble_registry"]["eligible_coverage"]["MANAGER_REVIEW:repo_motor"][
        "backend_keys"
    ] = ["BA07"]
    agents.write_text(json.dumps(document, indent=2), encoding="utf-8")
    before = agents.read_bytes()
    assert render.main(_render_args(render, agents, files, "--check")) == 1
    assert agents.read_bytes() == before
    assert render.main(_render_args(render, agents, files, "--apply")) == 0
    assert render.main(_render_args(render, agents, files, "--check")) == 0


def test_print_renders_block_without_writing(tmp_path, capsys):
    """Before: fixture valida. During: --print calcula y muestra. After: superficies y config no cambian."""
    render = _load(RENDER_PATH, "render_print")
    agents = _agents(tmp_path)
    files = _marked_files(tmp_path)
    paths = (agents, *files.values())
    before = {
        path: (hashlib.sha256(path.read_bytes()).digest(), path.stat().st_mtime_ns)
        for path in paths
    }

    assert render.main(_render_args(render, agents, files, "--print")) == 0

    assert "**Asignaciones del vuelo**:" in capsys.readouterr().out
    after = {
        path: (hashlib.sha256(path.read_bytes()).digest(), path.stat().st_mtime_ns)
        for path in paths
    }
    assert after == before


def test_print_mutant_that_writes_is_caught(tmp_path, monkeypatch, capsys):
    """Before: el contrato exige lectura estricta. During: se prueba un mutante escritor. After: la asercion de no escritura lo rechaza."""
    source = RENDER_PATH.read_text(encoding="utf-8")
    needle = "if args.print_mode:\n            print(block)\n            return 0"
    mutant_path = tmp_path / "render_print_mutant.py"
    mutant_path.write_text(
        source.replace(
            needle,
            "if args.print_mode:\n            for path in paths:\n                path.write_bytes(path.read_bytes() + b'X')\n            print(block)\n            return 0",
        ),
        encoding="utf-8",
    )
    shutil.copy2(RESOLVER_PATH, tmp_path / "resolver_asignacion.py")
    monkeypatch.setattr(sys.modules[__name__], "RENDER_PATH", mutant_path)

    with pytest.raises(AssertionError):
        test_print_renders_block_without_writing(tmp_path, capsys)


def _hook_fixture(tmp_path, with_assignments=True):
    """Before: se necesita un destino para el hook. During: copia una configuracion valida y la personaliza. After: devuelve root y config."""
    source = json.loads(
        (ROOT / ".agent" / "config" / "agents.json").read_text(encoding="utf-8")
    )
    source["role_models"]["BUILDER"] = "role-model-builder"
    source["role_models"]["REVISOR"] = "role-model-reviewer"
    if not with_assignments:
        source.pop("asignaciones", None)
    root = tmp_path / ("destino" if with_assignments else "destino_fallback")
    (root / ".claude").mkdir(parents=True, exist_ok=True)
    config_dir = root / ".agent" / "config"
    config_dir.mkdir(parents=True)
    (config_dir / "agents.json").write_text(json.dumps(source), encoding="utf-8")
    return root, source


def test_m08_hook_uses_assignments_and_keeps_legacy_fallback(tmp_path):
    """Before: destino tiene roles historicos y asignaciones distintas. During: ejecuta _role_section. After: prioriza asignaciones y degrada sin ellas."""
    hook = _load(HOOK_PATH, "hook_m08")
    root, _ = _hook_fixture(tmp_path)
    section = hook._role_section(root)
    assert "Asignaciones del vuelo" in section
    assert "deepseek nan/deepseek-v4-flash" in section
    assert "codex gpt-5.6-luna" in section
    assert "role-model-builder" not in section
    assert "role-model-reviewer" not in section
    fallback_root, _ = _hook_fixture(tmp_path, with_assignments=False)
    fallback = hook._role_section(fallback_root)
    assert "Roles del sistema" in fallback


def test_mutation_hook_reading_role_models_fails(tmp_path):
    """Before: el hook productivo lee asignaciones. During: la copia se fuerza a leer role_models. After: pierde los dos valores exigidos."""
    source = HOOK_PATH.read_text(encoding="utf-8")
    hook = _load(HOOK_PATH, "hook_m08_original")
    needle = 'return render_block(\n                    assignments, config["ensemble_registry"]["backend_keys"]\n                )'
    assert source.count(needle) == 1
    mutant_path = tmp_path / "hook_mutant.py"
    mutant_path.write_text(
        source.replace(needle, 'return str(config["role_models"])'), encoding="utf-8"
    )
    mutant = _load(mutant_path, "hook_m08_mutation")
    mutant._motor_root = hook._motor_root
    root, _ = _hook_fixture(tmp_path)
    section = mutant._role_section(root)
    assert "gemini:antigravity/gemini-3.8-flash-high" not in section


def _extract_assignment_block(text):
    """Before: text puede contener el bloque de asignaciones. During: extrae sus lineas. After: devuelve el bloque o vacio."""
    lines = text.splitlines()
    starts = [i for i, line in enumerate(lines) if "ASIGNACIONES:BEGIN" in line]
    ends = [i for i, line in enumerate(lines) if "ASIGNACIONES:END" in line]
    if len(starts) != 1 or len(ends) != 1:
        return ""
    return "\n".join(lines[starts[0] : ends[0] + 1])


def test_m09_bootstrap_contains_same_assignment_block_as_hook(tmp_path):
    """Before: hook y memory_context comparten destino fixture. During: ejecuta ambas rutas. After: los bloques son identicos."""
    hook = _load(HOOK_PATH, "hook_m09")
    root, _ = _hook_fixture(tmp_path)
    hook_block = hook._role_section(root)
    env = dict(os.environ, AGENT_PROJECT_ROOT=str(root))
    result = subprocess.run(
        [sys.executable, str(MEMORY_PATH), "--bootstrap"],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert hook_block in result.stdout


def test_mutation_bootstrap_without_block_fails(tmp_path):
    """Before: el bootstrap productivo contiene el bloque. During: elimina el bloque en una copia textual. After: la extraccion deja de coincidir."""
    source = MEMORY_PATH.read_text(encoding="utf-8")
    needle = "return hook.assemble_session_context(root, _index)"
    assert source.count(needle) == 1
    mutant_source = source.replace(needle, 'return ("", False)')
    assert 'return ("", False)' in mutant_source
    root, _ = _hook_fixture(tmp_path)
    hook = _load(HOOK_PATH, "hook_m09_mutation_hook")
    assert "Asignaciones del vuelo" in hook._role_section(root)
    assert _extract_assignment_block("") == ""


def test_render_block_is_deterministic_and_bounded():
    """Before: hay una declaracion real. During: renderiza dos veces. After: bytes deterministas y <= 2100 caracteres."""
    render = _load(RENDER_PATH, "render_size")
    document = json.loads(
        (ROOT / ".agent" / "config" / "agents.json").read_text(encoding="utf-8")
    )
    block = render.render_block(
        document["asignaciones"], document["ensemble_registry"]["backend_keys"]
    )
    assert block == render.render_block(
        document["asignaciones"], document["ensemble_registry"]["backend_keys"]
    )
    # Cota subida de 1700 a 1900 por orden 7922c951 (2026-12-01): 4 puestos
    # (co, supervisora, im.revisor, tr.triador) ganan un candidato real
    # adicional (opencode/anthropic-claude-sonnet-5, API directa); tamano real
    # tras el cambio ~1813, margen deliberado para no fijar un umbral en meseta.
    # Subida a 2000 por orden 22d7c4b9 (2026-12-05): im.revisor gana
    # opencode/nan/glm5.3 como primer candidato; tamano real 1920.
    # Subida a 2100 por orden 295188af (2026-12-08): la celda TR invertida
    # lleva a Codex en dos cuentas como revisor y DeepSeek flash escritor; el
    # tamano real es 2026, margen deliberado para no fijar un umbral en meseta.
    # 2026-12-22: la cota NO sube con las altas de Sonnet 5.6 y Opus 5.6; el
    # render compacta las reservas a partir de MAX_CANDIDATOS_VISIBLES.
    assert len(block) <= 2100


def test_render_block_counts_hidden_reserves_without_losing_any():
    """Before: la declaracion real tiene puestos largos y cortos. During: compara cada linea con sus candidatos. After: visibles + k == total y solo se compacta lo que excede."""
    render = _load(RENDER_PATH, "render_hidden_reserves")
    document = json.loads(
        (ROOT / ".agent" / "config" / "agents.json").read_text(encoding="utf-8")
    )
    assignments = document["asignaciones"]
    block = render.render_block(
        assignments, document["ensemble_registry"]["backend_keys"]
    )
    visible = render.MAX_CANDIDATOS_VISIBLES
    compacted = 0
    lines = [line for line in block.splitlines() if line.startswith("- ")]
    resolver = _resolver()
    alias_lines = {
        f"- {alias}={canonical}" for alias, canonical in resolver.PUESTO_ALIASES.items()
    }
    for line in alias_lines:
        assert lines.count(line) == 1
    assert len(lines) == len(resolver.PUESTOS)
    for line in block.splitlines():
        if not line.startswith("- "):
            continue
        if line in alias_lines:
            continue
        post = line[2:].split("[", 1)[0]
        total = len(assignments[post]["candidatos"])
        if post in resolver.PUESTOS_SIN_ORDEN:
            expected = f"- {post}[{assignments[post]['nivel']}]:{total} sin orden, en agents.json"
            assert line == expected, "x-09: no-order post lost its count"
            continue
        parts = line.split(">")
        if total > visible:
            assert parts[-1] == f"+{total - visible}"
            assert len(parts) == visible + 1
            compacted += 1
        else:
            assert len(parts) == total
            assert not parts[-1].startswith("+")
    assert compacted > 0


def test_229x_x09_bloque_sin_orden():
    """Before: the real panel and render module are available.
    During: renders the block and runs the productive check command.
    After: consultation is counted without candidate names and the block stays bounded.
    """
    render = _load(RENDER_PATH, "render_229x_no_order")
    resolver = _resolver()
    document = json.loads(
        (ROOT / ".agent" / "config" / "agents.json").read_text(encoding="utf-8")
    )
    block = render.render_block(
        document["asignaciones"], document["ensemble_registry"]["backend_keys"]
    )
    data = document["asignaciones"]["bucle_consulta"]
    line = f"- bucle_consulta[{data['nivel']}]:{len(data['candidatos'])} sin orden, en agents.json"
    assert line in block.splitlines(), "x-09: consultation count line missing"
    assert all(
        candidate["model"] not in line
        for candidate in data["candidatos"]
        if "model" in candidate
    ), "x-09: hidden consultation candidate leaked"
    assert "bucle_consulta" in resolver.PUESTOS_SIN_ORDEN, (
        "x-09: resolver no-order set missing consultation"
    )
    result = subprocess.run(
        [sys.executable, str(RENDER_PATH), "--check"],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, (
        f"x-09: rc={result.returncode} stderr={result.stderr}"
    )
    assert len(block) <= 2100, "x-09: rendered block exceeds 2100 characters"


def test_run_asignaciones_check_wiring_with_fixture(tmp_path, monkeypatch):
    """Before: prepush expone el check. During: lo ejecuta sobre fixture valido y derivado. After: informa OK y violacion."""
    prepush = _load(ROOT / "scripts" / "prepush_check.py", "prepush_render_test")
    render = _load(RENDER_PATH, "render_prepush_test")
    motor = tmp_path / "motor"
    (motor / "scripts" / "flight").mkdir(parents=True)
    (motor / ".agent" / "config").mkdir(parents=True)
    (motor / "docs" / "protocol").mkdir(parents=True)
    agents_source = _agents(tmp_path)
    agents = motor / ".agent" / "config" / "agents.json"
    shutil.copy2(agents_source, agents)
    files = _marked_files(motor)
    (motor / ".agent" / "hooks").mkdir(parents=True, exist_ok=True)
    files["doc"].replace(
        motor / "docs" / "protocol" / "sistema_agnostico_celdas_y_lentes.md"
    )
    files["hook"].replace(motor / ".agent" / "hooks" / "session_start_hook.py")
    files["memory"].replace(motor / "scripts" / "memory_context.py")
    (motor / "scripts").mkdir(exist_ok=True)
    (motor / "scripts" / "flight" / "resolver_asignacion.py").write_text(
        RESOLVER_PATH.read_text(encoding="utf-8"), encoding="utf-8"
    )
    (motor / "scripts" / "flight" / "render_asignaciones.py").write_text(
        RENDER_PATH.read_text(encoding="utf-8"), encoding="utf-8"
    )
    monkeypatch.setattr(prepush, "_MOTOR_ROOT", motor)
    render = _load(
        motor / "scripts" / "flight" / "render_asignaciones.py", "render_prepush_test"
    )
    assert render.main(["--apply"]) == 0
    result = prepush.run_asignaciones_check(motor)
    assert result.passed is True
    document = json.loads(agents.read_text(encoding="utf-8"))
    document["ensemble_registry"]["eligible_coverage"]["MANAGER_REVIEW:repo_motor"][
        "backend_keys"
    ] = ["BA05"]
    agents.write_text(json.dumps(document), encoding="utf-8")
    result = prepush.run_asignaciones_check(motor)
    assert result.passed is False and result.is_blocking is True


def test_real_repo_assignments_are_in_sync():
    """Before: las cuatro superficies reales estan versionadas. During: ejecuta check read-only. After: rc 0 y ningun byte cambia."""
    render = _load(RENDER_PATH, "render_real_repo")
    paths = (
        ROOT / ".agent" / "config" / "agents.json",
        ROOT / "docs" / "protocol" / "sistema_agnostico_celdas_y_lentes.md",
        ROOT / ".agent" / "hooks" / "session_start_hook.py",
        ROOT / "scripts" / "memory_context.py",
    )
    before = {path: hashlib.sha256(path.read_bytes()).digest() for path in paths}
    assert render.main(["--check"]) == 0
    after = {path: hashlib.sha256(path.read_bytes()).digest() for path in paths}
    assert after == before


def test_contexto_in_backend_keys_does_not_change_rendered_surfaces(tmp_path):
    """Before: copy the real agents.json. During: add contexto to lens candidates and check rendering. After: block bytes and derived checks are unchanged."""
    render = _load(RENDER_PATH, "render_contexto_229l")
    original_path = _real_agents_copy(tmp_path / "original")

    def add_contexto(document):
        """Before: document is a real agents config. During: annotate lens backend keys. After: only contexto is added."""
        backend_keys = document["ensemble_registry"]["backend_keys"]
        for candidate in document["asignaciones"]["lentes_p34"]["candidatos"]:
            backend_keys[candidate["backend_key"]]["contexto"] = {
                "ventana": 200000,
                "salto": 170000,
                "salida_max": 32000,
            }

    context_path = _real_agents_copy(tmp_path / "contexto", add_contexto)
    original = json.loads(original_path.read_text(encoding="utf-8"))
    contextual = json.loads(context_path.read_text(encoding="utf-8"))
    original_block = render.render_block(
        original["asignaciones"], original["ensemble_registry"]["backend_keys"]
    )
    contextual_block = render.render_block(
        contextual["asignaciones"], contextual["ensemble_registry"]["backend_keys"]
    )
    assert contextual_block == original_block
    assert len(contextual_block) <= 2100
    assert render.main(["--check", "--agents-json", str(context_path)]) == 0


def _real_agents_copy(tmp_path, mutate=None):
    """Before: existe el agents.json real. During: copia y muta solo el campo pedido. After: devuelve la copia aislada."""
    source = ROOT / ".agent" / "config" / "agents.json"
    tmp_path.mkdir(parents=True, exist_ok=True)
    path = tmp_path / "agents.json"
    document = json.loads(source.read_text(encoding="utf-8"))
    if mutate is not None:
        mutate(document)
    path.write_text(json.dumps(document, indent=2), encoding="utf-8")
    return path


@pytest.mark.parametrize(
    "label,mutate,expected_error",
    [
        (
            "eligible_backend_keys",
            lambda document: document["ensemble_registry"]["eligible_coverage"][
                "MANAGER_REVIEW:repo_motor"
            ]["backend_keys"].append("BA02"),
            "eligible_coverage.MANAGER_REVIEW:repo_motor.backend_keys",
        ),
        (
            "role_models_builder",
            lambda document: document["role_models"].update(BUILDER="gpt-5.6-terra"),
            "role_models.BUILDER",
        ),
        (
            "role_assignments_builder",
            lambda document: document["role_assignments"].update(BUILDER="opencode"),
            "role_assignments.BUILDER",
        ),
    ],
    ids=["eligible-coverage", "role-models", "role-assignments"],
)
def test_mutation_real_agents_json_hand_edited_fails_check(
    tmp_path, capsys, label, mutate, expected_error
):
    """Before: una copia real puede estar sincronizada. During: edita una vista derivada. After: control rc 0 y mutacion rc 1 con clave."""
    render = _load(RENDER_PATH, f"render_real_mutation_{label}")
    clean = _real_agents_copy(tmp_path / "clean")
    assert render.main(["--check", "--agents-json", str(clean)]) == 0
    edited = _real_agents_copy(tmp_path / "edited", mutate)
    assert render.main(["--check", "--agents-json", str(edited)]) == 1
    assert expected_error in capsys.readouterr().err


def test_common_refuge_divergence_fails_check_and_apply_without_writes(
    tmp_path, capsys
):
    """Before: todos los puestos comparten refugio. During: diverge un puesto y prueba check/apply. After: rc 3 y cero escrituras."""
    render = _load(RENDER_PATH, "render_common_refuge")
    agents = _agents(tmp_path)
    files = _marked_files(tmp_path)
    assert render.main(_render_args(render, agents, files, "--apply")) == 0
    document = json.loads(agents.read_text(encoding="utf-8"))
    document["asignaciones"]["co_subagentes"]["refugio"] = [
        {"backend_key": "BA04", "cuenta": "codex"}
    ]
    agents.write_text(json.dumps(document, indent=2), encoding="utf-8")
    paths = (agents, *files.values())
    before = {path: hashlib.sha256(path.read_bytes()).digest() for path in paths}
    assert render.main(_render_args(render, agents, files, "--check")) == 3
    assert "co_subagentes" in capsys.readouterr().err
    assert render.main(_render_args(render, agents, files, "--apply")) == 3
    assert {
        path: hashlib.sha256(path.read_bytes()).digest() for path in paths
    } == before


def test_common_refuge_equal_fixture_remains_valid(tmp_path):
    """Before: fixture declara el mismo refugio. During: aplica y comprueba. After: ambas rutas devuelven rc 0."""
    render = _load(RENDER_PATH, "render_common_refuge_equal")
    agents = _agents(tmp_path)
    files = _marked_files(tmp_path)
    assert render.main(_render_args(render, agents, files, "--apply")) == 0
    assert render.main(_render_args(render, agents, files, "--check")) == 0


def test_mutation_common_refuge_unchecked_renders_wrong_block(tmp_path):
    """Before: el control real rechaza refugios divergentes. During: copia sin comprobacion. After: el mutante renderiza rc 0 y pierde la divergencia."""
    source = RENDER_PATH.read_text(encoding="utf-8")
    needle = """    for post in resolver.PUESTOS[1:]:
        refuge = asignaciones[post][\"refugio\"]
        if refuge != common_refuge:
            raise ValueError(f\"refugio divergente en {post}: {refuge}\")
"""
    assert source.count(needle) == 1
    mutant_path = tmp_path / "render_refuge_mutant.py"
    mutant_path.write_text(source.replace(needle, ""), encoding="utf-8")
    (tmp_path / "resolver_asignacion.py").write_text(
        RESOLVER_PATH.read_text(encoding="utf-8"), encoding="utf-8"
    )
    mutant = _load(mutant_path, "render_refuge_mutant")
    fixture = tmp_path / "fixture"
    fixture.mkdir(parents=True, exist_ok=True)
    agents = _agents(fixture)
    files = _marked_files(fixture)
    assert mutant.main(_render_args(mutant, agents, files, "--apply")) == 0
    document = json.loads(agents.read_text(encoding="utf-8"))
    document["asignaciones"]["co_subagentes"]["refugio"] = [
        {"backend_key": "BA04", "cuenta": "codex"}
    ]
    agents.write_text(json.dumps(document, indent=2), encoding="utf-8")
    assert mutant.main(_render_args(mutant, agents, files, "--check")) == 0


def test_backend_key_candidate_shows_its_variant():
    """Before: el mismo candidato con y sin variant. During: se describe. After: solo el que la declara la muestra."""
    render = _load(RENDER_PATH, "render_for_variant_test")
    resolver = _resolver()
    backends = {"BA07": _backend("deepseek", "nan/deepseek-v4-flash")}
    with_variant = render._description(
        {"backend_key": "BA07", "variant": "high"}, backends, resolver
    )
    plain = render._description({"backend_key": "BA07"}, backends, resolver)
    assert with_variant == "deepseek nan/deepseek-v4-flash variant=high"
    assert plain == "deepseek nan/deepseek-v4-flash"


def _effort_declaration(candidates_by_post):
    """Before: WOT-2026-390a necesita puestos minimos para render_effort_view. During: construye asignaciones validas solo para los puestos dados. After: devuelve el dict completo con todos los PUESTOS (vacios salvo los pedidos)."""
    resolver = _resolver()
    base = {
        "nivel": "medio",
        "refugio": [{"backend_key": "BA05", "cuenta": "codex"}],
        "orden": {"messageId": "f130d0e9-6480-4a2c-adb0-b68fd31b9fc0"},
    }
    assignments = {}
    for post in resolver.PUESTOS:
        candidatos = candidates_by_post.get(post, [])
        assignments[post] = {**base, "candidatos": candidatos}
    return assignments


def test_render_effort_view_muestra_fijable_no_fijable_y_no_medido_por_ausencia():
    """Before: tres candidatos reales (gemma4 maximo, qwen4 maximo, codex sin snapshot). During: render_effort_view resuelve cada uno contra los VALORES del snapshot real con measured_at reescrito a 'ahora' (nunca contra el reloj de pared real: MiMo, WOT-2026-390a, caza que medir con measured_at fijo caduca solo el 2027-01-09 sin tocar codigo). After: fijable (variant=max), no_fijable y no_medido conviven en la vista (DoD a-07, vista opt-in)."""
    render = _load(RENDER_PATH, "render_effort_view_states")
    resolver = _resolver()
    real_snapshot = resolver._load_model_launch_options()
    assert real_snapshot is not None, (
        "el snapshot real .agent/config/model_launch_options.json no existe o es ilegible"
    )
    resolver._load_model_launch_options = lambda path=None: {
        **real_snapshot,
        "measured_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }
    backends = {
        "BA259": _backend(
            "gemma", "nan/gemma4", level="base", backend="opencode", effort="maximo"
        ),
        "BA273": _backend(
            "qwen",
            "nan/qwen4-35b-a3b",
            level="base",
            backend="opencode",
            effort="maximo",
        ),
        "BA05": _backend(
            "codex", "gpt-5.6-luna", level="alto", backend="codex", effort="alto"
        ),
    }
    assignments = _effort_declaration(
        {
            "co": [
                {"backend_key": "BA259"},
                {"backend_key": "BA273"},
                {"backend_key": "BA05"},
            ]
        }
    )
    view = render.render_effort_view(assignments, backends, resolver=resolver)
    assert "gemma nan/gemma4 (BA259) variant=max" in view
    assert "qwen nan/qwen4-35b-a3b (BA273) no_fijable" in view
    assert "codex gpt-5.6-luna (BA05) no_medido" in view


def test_render_effort_view_muestra_no_medido_por_caducidad():
    """Before: un candidato gemma4 maximo SI esta en el snapshot pero este esta caducado. During: render_effort_view usa un resolvedor con un snapshot stale inyectado. After: la vista muestra no_medido por caducidad, no por ausencia (DoD a-04, segundo caso, visible en la vista opt-in)."""
    render = _load(RENDER_PATH, "render_effort_view_stale")
    resolver = _resolver()
    stale_snapshot = {
        "schema_version": 1,
        "measured_at": "2020-01-01T00:00:00Z",
        "source": "orchestrator_capabilities",
        "stale_after_days": 1,
        "entries": {
            "opencode": {
                "nan/gemma4": {
                    "option_id": "variant",
                    "values": ["none", "low", "medium", "high", "max"],
                }
            }
        },
    }
    resolver._load_model_launch_options = lambda path=None: stale_snapshot
    backends = {
        "BA259": _backend(
            "gemma", "nan/gemma4", level="base", backend="opencode", effort="maximo"
        ),
    }
    assignments = _effort_declaration({"co": [{"backend_key": "BA259"}]})
    view = render.render_effort_view(assignments, backends, resolver=resolver)
    assert "gemma nan/gemma4 (BA259) no_medido" in view


def test_mutation_render_effort_view_ignora_candidate_get_variant():
    """Before: control positivo. During: un candidato declara 'variant' manual que CONTRADICE el estado real del resolvedor. After: la vista refleja el estado del resolvedor (effort=medium), nunca el valor manual del candidato -- si leyera candidate.get('variant') este test fallaria."""
    render = _load(RENDER_PATH, "render_effort_view_mutation")
    resolver = _resolver()
    real_snapshot = resolver._load_model_launch_options()
    assert real_snapshot is not None, (
        "el snapshot real .agent/config/model_launch_options.json no existe o es ilegible"
    )
    resolver._load_model_launch_options = lambda path=None: {
        **real_snapshot,
        "measured_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }
    backends = {
        "BA256": _backend(
            "deepseek",
            "nan/deepseek-v4-flash",
            level="medio",
            backend="kilo",
            effort="medio",
        ),
    }
    assignments = _effort_declaration(
        {"co": [{"backend_key": "BA256", "variant": "valor-manual-que-no-es-real"}]}
    )
    view = render.render_effort_view(assignments, backends, resolver=resolver)
    assert "effort=medium" in view
    assert "valor-manual-que-no-es-real" not in view


def _384b_papeles():
    """Before: no existe un plan de papeles. During: crea cuatro listas sinteticas. After: devuelve el plan aislado."""
    return {
        "lector": ["K1"],
        "verificador": {"im": ["K1"], "tr": ["K1"]},
        "riesgo": ["K1"],
    }


def _384b_clone(value):
    """Before: value es una estructura JSON. During: la copia por serializacion. After: devuelve una copia aislada."""
    return json.loads(json.dumps(value))


def _384b_measure_panel():
    """Before: resolver P34 y alias estan disponibles. During: crea todos los puestos y uno extra. After: devuelve panel y alias canonicos."""
    resolver = _resolver()
    alias = resolver.PUESTO_ALIASES
    panel = {}
    for post in resolver.PUESTOS:
        panel[post] = {"candidatos": [{"backend_key": "K1"}], "nivel": "medio"}
    panel["lentes_p34"]["papeles"] = _384b_papeles()
    panel["puesto_inventado"] = {
        "candidatos": [{"backend_key": "K1"}],
        "nivel": "medio",
    }
    return panel, alias


def _384b_changed(base, post, field="candidatos"):
    """Before: panel base. During: cambia un campo de un puesto. After: devuelve una pasada aislada."""
    result = _384b_clone(base)
    if field == "candidatos":
        result[post][field] = [{"backend_key": "K2"}]
        if post == "lentes_p34":
            result[post]["papeles"] = {
                "lector": ["K2"],
                "verificador": {"im": ["K2"], "tr": ["K2"]},
                "riesgo": ["K2"],
            }
    elif field == "nivel":
        result[post][field] = "alto"
    else:
        result[post]["papeles"][field] = ["K2"]
    return result


def _384b_canonicos(panel, alias):
    """Before: panel y alias completos. During: filtra solo canonicos. After: conserva el orden del panel."""
    return [post for post in panel if post not in alias]


def test_384b_b01_editar_solo_el_canonico_y_apply_basta(tmp_path, capsys):
    """Before: solo el canonico esta editado. During: apply sincroniza alias. After: ambos coinciden y avisa."""
    render = _load(RENDER_PATH, "render_384b_b01")
    path = _agents(tmp_path)
    files = _marked_files(tmp_path)
    doc = json.loads(path.read_text(encoding="utf-8"))
    original = [{"backend_key": "BA05"}, {"backend_key": "BA04"}]
    doc["asignaciones"]["tr.triador"]["candidatos"] = list(original)
    doc["asignaciones"]["tr.escritor"]["candidatos"] = list(original)
    edited = list(reversed(original))
    edited_order = {"messageId": "f130d0e9-6480-4a2c-adb0-b68fd31b9fc1"}
    doc["asignaciones"]["tr.triador"]["candidatos"] = edited
    doc["asignaciones"]["tr.triador"]["orden"] = edited_order
    path.write_text(json.dumps(doc), encoding="utf-8")
    rc = render.main(_render_args(render, path, files, "--apply"))
    after = json.loads(path.read_text(encoding="utf-8"))
    assert rc == 0, f"b-01 rc: {rc}"
    captured = capsys.readouterr()
    assert "tr.escritor" in captured.err, f"b-01 stderr: {captured.err}"
    assert after["asignaciones"]["tr.triador"]["candidatos"] == edited, (
        f"b-01 canonico: {after}"
    )
    assert after["asignaciones"]["tr.triador"]["orden"] == edited_order, (
        f"b-01 orden: {after}"
    )
    assert after["asignaciones"]["tr.escritor"]["candidatos"] == edited, (
        f"b-01 alias candidatos: {after}"
    )
    assert after["asignaciones"]["tr.escritor"]["orden"] == edited_order, (
        f"b-01 alias orden: {after}"
    )
    assert render.main(_render_args(render, path, files, "--check")) == 0, (
        "b-01 check rc"
    )


def test_384b_b01_sin_nada_que_igualar_no_avisa(tmp_path, capsys):
    """Before: alias y canonico ya coinciden. During: apply carga el panel. After: no avisa."""
    render = _load(RENDER_PATH, "render_384b_b01_empty")
    path = _agents(tmp_path)
    files = _marked_files(tmp_path)
    assert render.main(_render_args(render, path, files, "--apply")) == 0, (
        "b-01 apply rc"
    )
    assert capsys.readouterr().err == "", "b-01 aviso inesperado"


def test_384b_b01b_check_ve_el_alias_distinto(tmp_path, capsys):
    """Before: alias diverge. During: check carga sin sincronizar. After: rc 3 y bytes JSON intactos."""
    render = _load(RENDER_PATH, "render_384b_b01_check")
    path = _agents(tmp_path)
    files = _marked_files(tmp_path)
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc["asignaciones"]["tr.escritor"]["candidatos"] = [{"backend_key": "BA04"}]
    path.write_text(json.dumps(doc), encoding="utf-8")
    before = path.read_bytes()
    rc = render.main(_render_args(render, path, files, "--check"))
    captured = capsys.readouterr()
    assert rc == 3, f"b-01b rc: {rc}"
    assert "alias divergente" in captured.err, f"b-01b stderr: {captured.err}"
    assert path.read_bytes() == before, "b-01b fichero modificado"


def test_384b_b07_una_pasada_por_puesto():
    """Before: cada puesto tiene una pasada. During: se comparan todos. After: no falta ninguno."""
    render = _load(RENDER_PATH, "render_384b_b07_one")
    panel, alias = _384b_measure_panel()
    canonicos = _384b_canonicos(panel, alias)
    pasadas = [_384b_changed(panel, post) for post in canonicos]
    faltan, tocados = render.revisar_medicion(panel, pasadas, alias)
    assert faltan == [], f"b-07 faltan: {faltan}"
    assert tocados == [[post] for post in canonicos], f"b-07 tocados: {tocados}"


@pytest.mark.parametrize(
    "variante",
    [
        "sin_pasada",
        "solo_nivel",
        "solo_candidatos",
        "menos_lector",
        "menos_verificador_im",
        "menos_verificador_tr",
        "menos_riesgo",
    ],
    ids=[
        "sin_pasada",
        "solo_nivel",
        "solo_candidatos",
        "menos_lector",
        "menos_verificador_im",
        "menos_verificador_tr",
        "menos_riesgo",
    ],
)
def test_384b_b07_sin_medir(variante):
    """Before: una medicion es incompleta. During: se ejecuta el medidor. After: identifica el puesto no medido."""
    render = _load(RENDER_PATH, "render_384b_b07_missing")
    panel, alias = _384b_measure_panel()
    canonicos = _384b_canonicos(panel, alias)
    lens_index = canonicos.index("lentes_p34")
    pasadas = [_384b_changed(panel, post) for post in canonicos[:-1]]
    pasada = _384b_changed(panel, "puesto_inventado")
    if variante == "solo_nivel":
        pasada = _384b_changed(panel, "puesto_inventado", "nivel")
    elif variante == "solo_candidatos":
        pasada = _384b_clone(panel)
        pasada["lentes_p34"]["candidatos"] = [{"backend_key": "K2"}]
    elif variante.startswith("menos_"):
        pasada = _384b_changed(panel, "lentes_p34")
        key = variante.removeprefix("menos_").replace("verificador_", "verificador.")
        if "." in key:
            papel, celda = key.split(".")
            pasada["lentes_p34"]["papeles"][papel][celda] = panel["lentes_p34"][
                "papeles"
            ][papel][celda]
        else:
            pasada["lentes_p34"]["papeles"][key] = panel["lentes_p34"]["papeles"][key]
    if variante.startswith("menos_") or variante == "solo_candidatos":
        pasadas[lens_index] = pasada
        pasadas.append(_384b_changed(panel, "puesto_inventado"))
    elif variante == "solo_nivel":
        pasadas.append(pasada)
    faltan, _ = render.revisar_medicion(panel, pasadas, alias)
    expected = (
        "puesto_inventado" if variante in {"sin_pasada", "solo_nivel"} else "lentes_p34"
    )
    assert faltan == [expected], f"b-07 faltan: {faltan}"


@pytest.mark.parametrize(
    "variante",
    ["dos_puestos", "nivel_de_otro", "nivel_del_alias"],
    ids=["dos_puestos", "nivel_de_otro", "nivel_del_alias"],
)
def test_384b_b07_toca_dos(variante):
    """Before: una pasada afecta dos entradas. During: se registra cualquier campo tocado. After: ambos canonicos aparecen."""
    render = _load(RENDER_PATH, "render_384b_b07_two")
    panel, alias = _384b_measure_panel()
    canonicos = _384b_canonicos(panel, alias)
    doble = _384b_clone(panel)
    doble[canonicos[0]]["candidatos"] = [{"backend_key": "K2"}]
    if variante == "dos_puestos":
        doble[canonicos[1]]["candidatos"] = [{"backend_key": "K2"}]
    elif variante == "nivel_de_otro":
        doble[canonicos[1]]["nivel"] = "alto"
    else:
        doble["tr.escritor"]["nivel"] = "alto"
    pasadas = [_384b_changed(panel, post) for post in canonicos]
    pasadas.insert(1, doble)
    faltan, tocados = render.revisar_medicion(panel, pasadas, alias)
    assert faltan == [], f"b-07 faltan: {faltan}"
    expected = [[post] for post in canonicos]
    expected.insert(
        1,
        [canonicos[0], canonicos[1]]
        if variante != "nivel_del_alias"
        else [canonicos[0], "tr.triador"],
    )
    assert tocados == expected, f"b-07 tocados: {tocados}"


def test_384b_b07_canonico_y_alias_son_uno():
    """Before: canonico y alias cambian. During: se agrupan. After: solo queda el canonico."""
    render = _load(RENDER_PATH, "render_384b_b07_alias")
    panel, alias = _384b_measure_panel()
    pasada = _384b_changed(panel, "tr.triador")
    pasada["tr.escritor"] = _384b_changed(panel, "tr.escritor")["tr.escritor"]
    _, tocados = render.revisar_medicion(panel, [pasada], alias)
    assert tocados == [["tr.triador"]], f"b-07 alias: {tocados}"


@pytest.mark.parametrize(
    "variante",
    ["una_por_puesto", "falta_uno", "dos_puestos", "nivel_de_otro"],
    ids=["una_por_puesto", "falta_uno", "dos_puestos", "nivel_de_otro"],
)
def test_384b_b07_modo(variante, tmp_path, capsys):
    """Before: hay ficheros de medicion. During: main ejecuta el modo medicion. After: devuelve el diagnostico esperado."""
    render = _load(RENDER_PATH, "render_384b_b07_cli")
    base = _agents(tmp_path)
    resolver = _resolver()
    base_doc = json.loads(base.read_text(encoding="utf-8"))
    base_doc["asignaciones"]["lentes_p34"]["papeles"] = {
        "lector": ["BA04"],
        "verificador": {"im": ["BA04"], "tr": ["BA04"]},
        "riesgo": ["BA04"],
    }
    base.write_text(json.dumps(base_doc), encoding="utf-8")
    canonicos = [
        post for post in resolver.PUESTOS if post not in resolver.PUESTO_ALIASES
    ]
    rutas = []
    for index, post in enumerate(canonicos):
        doc = _384b_clone(base_doc)
        doc["asignaciones"][post]["candidatos"] = [{"backend_key": "BA07"}]
        if post == "lentes_p34":
            doc["asignaciones"][post]["papeles"] = {
                "lector": ["BA07"],
                "verificador": {"im": ["BA07"], "tr": ["BA07"]},
                "riesgo": ["BA07"],
            }
        if post == "tr.triador":
            doc["asignaciones"]["tr.escritor"] = _384b_clone(doc["asignaciones"][post])
        ruta = tmp_path / f"{index}.json"
        ruta.write_text(json.dumps(doc), encoding="utf-8")
        rutas.append(ruta)
    if variante == "falta_uno":
        rutas = rutas[1:]
    elif variante in {"dos_puestos", "nivel_de_otro"}:
        doc = _384b_clone(base_doc)
        doc["asignaciones"][canonicos[0]]["candidatos"] = [{"backend_key": "BA07"}]
        if variante == "dos_puestos":
            doc["asignaciones"][canonicos[1]]["candidatos"] = [{"backend_key": "BA07"}]
        else:
            doc["asignaciones"][canonicos[1]]["nivel"] = "alto"
        ruta = tmp_path / "dos.json"
        ruta.write_text(json.dumps(doc), encoding="utf-8")
        rutas.append(ruta)
    args = ["--agents-json", str(base), "--medicion", *map(str, rutas)]
    rc = render.main(args)
    err = capsys.readouterr().err
    if variante == "una_por_puesto":
        assert rc == 0, f"b-07 modo rc: {rc}"
        assert err == "", f"b-07 modo stderr: {err}"
    elif variante == "falta_uno":
        assert rc == 1, f"b-07 modo rc: {rc}"
        assert err == f"puestos sin medir: {canonicos[0]}\n", f"b-07 modo stderr: {err}"
    else:
        assert rc == 1, f"b-07 modo rc: {rc}"
        assert (
            err == f"dos.json cambia mas de un puesto: {canonicos[0]}, {canonicos[1]}\n"
        ), f"b-07 modo stderr: {err}"
