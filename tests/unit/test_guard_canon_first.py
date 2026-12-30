"""Tests for the canon-first PreToolUse hook."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.conftest import REAL_SYSTEM_TEMP


ROOT = Path(__file__).resolve().parents[2]
ORDER = '"$PY" scripts/flight/registry_ops.py asiento --code IM-1-1 --status PAUSADA --apply'


@pytest.fixture
def outside():
    """Give a folder outside every motor checkout.

    Before: ``tmp_path`` lives inside this motor in a serial run (tests/conftest.py),
        and the hook does not open the scripts of a motor checkout.
    During: a folder is created under the real system temp.
    After: the folder is removed, also when the test fails.
    """
    folder = Path(tempfile.mkdtemp(prefix="canon_first_", dir=REAL_SYSTEM_TEMP))
    yield folder
    shutil.rmtree(folder, ignore_errors=True)


def _hook():
    """Load a fresh hook module from the canonical root.

    Before: the canonical hook path is resolved from this test file.
    During: importlib executes the hook under a unique module name.
    After: a fresh module object is returned for one test.
    """
    path = ROOT / ".agent/hooks/guard_canon_first.py"
    name = f"guard_canon_first_{id(path)}_{id(object())}"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _transcript(path, texts, compact=False):
    """Write toy transcript result records to a temporary file.

    Before: text results and an optional compaction marker are supplied.
    During: each result becomes one JSONL user/tool_result record.
    After: the transcript path contains exactly the requested visible history.
    """
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        for text in texts:
            handle.write(
                json.dumps(
                    {
                        "type": "user",
                        "message": {
                            "content": [{"type": "tool_result", "content": text}]
                        },
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
        if compact:
            handle.write(
                json.dumps({"type": "system", "subtype": "compact_boundary"}) + "\n"
            )


def _read_sed(message):
    """Read every sed range named by a hook denial message.

    Before: the hook stderr contains one or more canonical sed commands.
    During: each command's inclusive line range is read from its quoted path.
    After: the exact official section text is returned for transcript replay.
    """
    result = []
    for first, last, raw in re.findall(r"sed -n '(\d+),(\d+)p' \"([^\"]+)\"", message):
        lines = Path(raw).read_text(encoding="utf-8").splitlines()
        result.append("\n".join(lines[int(first) - 1 : int(last)]))
    return result


def _run(
    command,
    transcript,
    monkeypatch,
    capsys,
    active=True,
    tool="Bash",
    cwd=ROOT,
    failing=False,
):
    """Run main in-process with the requested coordinator predicate.

    Before: command, transcript, tool and coordinator state define one payload.
    During: stdin and hook loading are patched, then main runs with captured streams.
    After: the return code, stdout and stderr are returned as a measured tuple.
    """
    hook = _hook()
    payload = {
        "tool_name": tool,
        "tool_input": {"command": command},
        "cwd": str(cwd),
        "transcript_path": str(transcript),
    }
    monkeypatch.setattr(
        sys, "stdin", io.StringIO(json.dumps(payload, ensure_ascii=False))
    )
    real_load = hook._load

    def load(path, name):
        """Return a coordinator double or load the requested real module.

        Before: the hook asks for the coordinator notice or a canonical module.
        During: the requested notice is replaced by the selected toy behavior.
        After: all other module loads use the original loader.
        """
        if name == "canon_first_co":
            if failing:

                def failing_coordinator(value):
                    """Raise the toy coordinator failure requested by c-07.

                    Before: the hook is about to query coordinator activity.
                    During: the toy predicate raises a runtime failure.
                    After: the hook's fail-open boundary handles that failure.
                    """
                    raise RuntimeError("toy failure")

                return SimpleNamespace(_is_active_coordinator=failing_coordinator)
            return SimpleNamespace(_is_active_coordinator=lambda value: active)
        return real_load(path, name)

    monkeypatch.setattr(hook, "_load", load)
    rc = hook.main()
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


def test_425b_c01_sin_leer_para_y_ensena_la_lectura(tmp_path, monkeypatch, capsys):
    """Check every supported order form before canon is visible.

    Before: no canon is visible.
    During: five order forms run.
    After: all deny with two sed commands.
    """
    transcript = tmp_path / "t.jsonl"
    _transcript(transcript, [])
    commands = [
        ORDER,
        '"$PY" -X utf8 scripts/flight/registry_ops.py asiento --code IM-1-1 --status PAUSADA --apply',
        "run asiento $PY scripts/flight/registry_ops.py asiento --code IM-1-1 --status PAUSADA --apply",
        "env -u X python scripts/flight/registry_ops.py asiento --status PAUSADA",
        "python -m scripts.flight.registry_ops asiento --status PAUSADA",
    ]
    values = [_run(command, transcript, monkeypatch, capsys) for command in commands]
    visto = (
        [value[0] for value in values],
        "A-25 «poner en pausa" in values[0][2],
        values[0][2].count("sed -n '"),
    )
    assert visto == ([2, 2, 2, 2, 2], True, 2), f"c-01 {visto}"


def test_425b_c02_obedecida_la_lectura_pasa(tmp_path, monkeypatch, capsys):
    """Check that replaying each requested sed form permits the order.

    Before: the order is denied.
    During: its sed output is replayed four ways.
    After: every form passes silently.
    """
    transcript = tmp_path / "t.jsonl"
    _transcript(transcript, [])
    first = _run(ORDER, transcript, monkeypatch, capsys)
    text = _read_sed(first[2])
    forms = [
        "\n".join(text),
        "\n".join(
            f"   {n}\t{x}" for n, x in enumerate("\n".join(text).splitlines(), 1)
        ),
        "\n".join(f"{n}→{x}" for n, x in enumerate("\n".join(text).splitlines(), 1)),
        "\n".join(
            f"ruta/x.md:{n}:{x}" for n, x in enumerate("\n".join(text).splitlines(), 1)
        ),
    ]
    values = []
    for value in forms:
        _transcript(transcript, [value])
        values.append(_run(ORDER, transcript, monkeypatch, capsys))
    visto = [(value[0], value[2]) for value in values]
    assert visto == [(0, "")] * 4, f"c-02 {visto}"


def test_425b_c03_leida_a_medias_para(tmp_path, monkeypatch, capsys):
    """Check that omitting the last nonempty line of each section denies.

    Before: the complete sections pass.
    During: the last nonempty line of every section is removed.
    After: the partial read denies.
    """
    transcript = tmp_path / "t.jsonl"
    _transcript(transcript, [])
    first = _run(ORDER, transcript, monkeypatch, capsys)
    sections = _read_sed(first[2])
    partial_sections = []
    for section in sections:
        lines = section.splitlines()
        last = next(i for i in range(len(lines) - 1, -1, -1) if lines[i].strip())
        lines.pop(last)
        partial_sections.append("\n".join(lines))
    text = "\n".join(sections)
    _transcript(transcript, partial_sections)
    partial = _run(ORDER, transcript, monkeypatch, capsys)
    _transcript(transcript, [text])
    full = _run(ORDER, transcript, monkeypatch, capsys)
    visto = (full[0], partial[0])
    assert visto == (0, 2), f"c-03 {visto}"


def test_425b_c04_compactada_despues_para(tmp_path, monkeypatch, capsys):
    """Check that compaction invalidates previously visible canon.

    Before: the section is read.
    During: compaction is appended.
    After: the same order denies again.
    """
    transcript = tmp_path / "t.jsonl"
    _transcript(transcript, [])
    first = _run(ORDER, transcript, monkeypatch, capsys)
    text = "\n".join(_read_sed(first[2]))
    _transcript(transcript, [text])
    before = _run(ORDER, transcript, monkeypatch, capsys)
    _transcript(transcript, [text], compact=True)
    after = _run(ORDER, transcript, monkeypatch, capsys)
    visto = (before[0], after[0])
    assert visto == (0, 2), f"c-04 {visto}"


def test_425b_c05_guion_de_fuera_para(outside, monkeypatch, capsys):
    """Check outside scripts launched through each supported form.

    Before: an outside script contains the order.
    During: five launch forms are checked.
    After: four deny and echo passes.
    """
    transcript = outside / "t.jsonl"
    _transcript(transcript, [])
    folder = outside / "co999"
    folder.mkdir()
    script = folder / "x.sh"
    script.write_text(ORDER + "\n", encoding="utf-8")
    quiet = outside / "quiet.sh"
    quiet.write_text("echo hola\n", encoding="utf-8")
    new = outside / "nuevo.sh"
    heredoc = f"cat > {new.as_posix()} <<'FIN'\n{ORDER}\nFIN\nbash {new.as_posix()}"
    commands = [
        f'G="{outside.as_posix()}"; bash $G/co999/x.sh',
        f"cd {folder.as_posix()} && bash x.sh",
        f'"C:/Program Files/Git/bin/bash.exe" {script.as_posix()}',
        heredoc,
        f"bash {quiet.as_posix()}",
    ]
    values = [_run(command, transcript, monkeypatch, capsys) for command in commands]
    visto = [value[0] for value in values]
    assert visto == [2, 2, 2, 2, 0], f"c-05 {visto}"


def test_425b_c06_nombrar_o_pedir_ayuda_pasa(tmp_path, monkeypatch, capsys):
    """Check that inspection, naming and help commands pass.

    Before: commands only inspect or name the program.
    During: five inspection forms run.
    After: all pass.
    """
    transcript = tmp_path / "t.jsonl"
    _transcript(transcript, [])
    commands = [
        "grep -n x scripts/flight/registry_ops.py asiento PAUSADA",
        '"$PY" -m ruff check scripts/flight/registry_ops.py asiento PAUSADA',
        "sed -n 1,9p scripts/flight/registry_ops.py",
        '"$PY" tests/unit/test_registry_ops.py asiento PAUSADA',
        '"$PY" scripts/flight/registry_ops.py asiento --help',
    ]
    values = [_run(command, transcript, monkeypatch, capsys) for command in commands]
    visto = [value[0] for value in values]
    assert visto == [0] * 5, f"c-06 {visto}"


def test_425b_c07_solo_la_coordinadora_activa(tmp_path, monkeypatch, capsys):
    """Check active, inactive and failing coordinator predicates.

    Before: the predicate varies across calls.
    During: false, true and loader failure are measured.
    After: only active denies.
    """
    transcript = tmp_path / "t.jsonl"
    _transcript(transcript, [])
    inactive = _run(ORDER, transcript, monkeypatch, capsys, active=False)
    active = _run(ORDER, transcript, monkeypatch, capsys, active=True)
    failure = _run(ORDER, transcript, monkeypatch, capsys, failing=True)
    visto = (
        (inactive[0], inactive[1], inactive[2]),
        active[0],
        (failure[0], failure[1], failure[2]),
    )
    assert visto == ((0, "", ""), 2, (0, "", "")), f"c-07 {visto}"


def test_425b_c08_apuntar_en_la_cola_pide_cruzar(tmp_path, monkeypatch, capsys):
    """Check that apuntar requests the queue-crossing canon section.

    Before: apuntar runs without the new queue section visible.
    During: the denial is read and the command is repeated.
    After: A-26 is requested, its text is visible, and the repeat passes.
    """
    transcript = tmp_path / "t.jsonl"
    _transcript(transcript, [])
    command = '"$PY" scripts/flight/cola_pytest.py apuntar --ticket X'
    first = _run(command, transcript, monkeypatch, capsys)
    asked = re.findall(r"\bA-\d+\b", first[2])
    text = "\n".join(_read_sed(first[2]))
    _transcript(transcript, [text])
    second = _run(command, transcript, monkeypatch, capsys)
    visto = (first[0], asked, "se cruzan las rutas" in text, second[0])
    assert visto == (2, ["A-26"], True, 0), f"c-08 {visto}"


def test_425b_c09_dueno_plantilla_pasa(tmp_path, monkeypatch, capsys):
    """Check that a template-owned mapped program passes.

    Before: a template-owned mapped program is requested.
    During: the hook inspects it.
    After: it passes silently.
    """
    transcript = tmp_path / "t.jsonl"
    _transcript(transcript, [])
    value = _run(
        '"$PY" scripts/flight/ctx_tick.py --x', transcript, monkeypatch, capsys
    )
    visto = (value[0], value[2])
    assert visto == (0, ""), f"c-09 {visto}"


def test_425b_c10_texto_cambiado_para(tmp_path, monkeypatch, capsys):
    """Check that changing the last nonempty line of each section denies.

    Before: the complete sections are read.
    During: the last nonempty line of every section changes.
    After: the changed section denies.
    """
    transcript = tmp_path / "t.jsonl"
    _transcript(transcript, [])
    first = _run(ORDER, transcript, monkeypatch, capsys)
    text = "\n".join(_read_sed(first[2]))
    changed_sections = []
    for section in _read_sed(first[2]):
        lines = section.splitlines()
        last = next(i for i in range(len(lines) - 1, -1, -1) if lines[i].strip())
        lines[last] += " palabra"
        changed_sections.append("\n".join(lines))
    _transcript(transcript, changed_sections)
    altered = _run(ORDER, transcript, monkeypatch, capsys)
    _transcript(transcript, [text])
    original = _run(ORDER, transcript, monkeypatch, capsys)
    visto = (original[0], altered[0])
    assert visto == (0, 2), f"c-10 {visto}"


def test_425b_c11_powershell_para(tmp_path, monkeypatch, capsys):
    """Check that PowerShell denies while Read only names the order.

    Before: PowerShell invokes the mapped program and Read names it.
    During: both tools are sent.
    After: only PowerShell denies.
    """
    transcript = tmp_path / "t.jsonl"
    _transcript(transcript, [])
    command = '& "$P" "$M\\scripts\\flight\\registry_ops.py" asiento --status PAUSADA'
    powershell = _run(command, transcript, monkeypatch, capsys, tool="PowerShell")
    read = _run(command, transcript, monkeypatch, capsys, tool="Read")
    visto = (powershell[0], read[0])
    assert visto == (2, 0), f"c-11 {visto}"


def test_425b_c12_cableado_en_settings(tmp_path, monkeypatch, capsys):
    """Check that the hook is wired across all settings events.

    Before: the settings file contains entries for all hook events.
    During: entries mentioning the canon-first hook are compared to its generator.
    After: exactly the Bash|PowerShell command is wired canonically.
    """
    settings = json.loads((ROOT / ".claude/settings.json").read_text(encoding="utf-8"))
    entries = [
        (event, entry)
        for event, group in settings["hooks"].items()
        for entry in group
        if "guard_canon_first.py" in json.dumps(entry)
    ]
    source = ROOT / ".agent/hooks/claude_guard_entry.py"
    spec = importlib.util.spec_from_file_location("claude_guard_entry_c12", source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    expected = module.canonical_command_for("guard_canon_first.py")
    visto = [
        (event, entry.get("matcher"), entry["hooks"][0]["command"] == expected)
        for event, entry in entries
    ]
    assert visto == [("PreToolUse", "Bash|PowerShell", True)], f"c-12 {visto}"


def test_425b_c13_entrada_y_salida_en_utf8(tmp_path, monkeypatch, capsys):
    """Check UTF-8 output from a child process with a legacy locale.

    Before: a child process uses a non-UTF8 locale.
    During: it loads the hook with UTF8 JSON.
    After: denial text remains legible.
    """
    transcript = tmp_path / "t.jsonl"
    _transcript(transcript, [])
    payload = {
        "tool_name": "Bash",
        "tool_input": {"command": "echo «Á»; " + ORDER},
        "cwd": str(ROOT),
        "transcript_path": str(transcript),
    }
    hook = (ROOT / ".agent/hooks/guard_canon_first.py").as_posix()
    code = "import importlib.util,json,sys; s=importlib.util.spec_from_file_location('h',sys.argv[1]); m=importlib.util.module_from_spec(s); s.loader.exec_module(m); r=m._load; m._load=lambda p,n:type('N',(),{'_is_active_coordinator':lambda self,x:True})() if n=='canon_first_co' else r(p,n); raise SystemExit(m.main())"
    env = {key: value for key, value in os.environ.items() if key != "PYTHONUTF8"}
    env["PYTHONIOENCODING"] = "cp1252"
    value = subprocess.run(
        [sys.executable, "-X", "utf8=0", "-c", code, hook],
        input=json.dumps(payload, ensure_ascii=False),
        text=True,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        env=env,
    )
    visto = (value.returncode, "«asiento, alta y nota" in value.stderr)
    assert visto == (2, True), f"c-13 {visto}"


def test_425b_c14_cadena_de_guiones_e_import_paran(outside, monkeypatch, capsys):
    """Check recursive scripts and imports from outside the motor.

    Before: scripts chain through bash and import.
    During: both outside forms are inspected.
    After: both deny.
    """
    transcript = outside / "t.jsonl"
    _transcript(transcript, [])
    folder = outside / "chain"
    folder.mkdir()
    (folder / "b.sh").write_text(ORDER + "\n", encoding="utf-8")
    (folder / "a.sh").write_text(
        f"bash {(folder / 'b.sh').as_posix()}\n", encoding="utf-8"
    )
    (folder / "i.py").write_text("import registry_ops\n", encoding="utf-8")
    values = [
        _run(f"bash {(folder / 'a.sh').as_posix()}", transcript, monkeypatch, capsys),
        _run(f"python {(folder / 'i.py').as_posix()}", transcript, monkeypatch, capsys),
    ]
    visto = (values[0][0], values[1][0])
    assert visto == (2, 2), f"c-14 {visto}"


def test_425b_c15_escribir_un_guion_pasa(outside, monkeypatch, capsys):
    """Check the twelve heredoc forms against the canon-first filter.

    Before: ``y.sh`` exists with the mapped order; ``x.sh`` and ``notas.md`` do not.
    During: each requested heredoc form is passed through the hook in order.
    After: the measured return codes match the c-15 contract.
    """
    transcript = outside / "t.jsonl"
    _transcript(transcript, [])
    body = f"for a in 1; do\ndone\n{ORDER}"
    script = outside / "y.sh"
    script.write_text(ORDER + "\n", encoding="utf-8")
    root = outside.as_posix()
    commands = [
        f"cat > {root}/x.sh <<'FIN'\n{body}\nFIN",
        f"bash <<'FIN'\n{body}\nFIN",
        f"cat > {root}/notas.md <<'FIN'\nrelanzar con: bash {root}/y.sh\nFIN",
        f"cat >> {root}/notas.md <<FIN\n{ORDER}\nFIN",
        f"cat > {root}/x.sh <<'FIN'\n{ORDER}\nFIN\nbash {root}/x.sh",
        f"cat > {root}/x.sh <<'FIN' && bash {root}/x.sh\n{ORDER}\nFIN",
        f"cat > {root}/x.sh <<'FIN'\n{ORDER}\nFIN\ncd {root} && ./x.sh",
        f"cat >> {root}/notas.md <<FIN\nestado: $(bash {root}/y.sh)\nFIN",
        f"cat > {root}/x.sh <<'FIN' 2>/dev/null\n{ORDER}\nFIN\nbash {root}/x.sh",
        f"cat <<'FIN' 2>/dev/null | bash\n{ORDER}\nFIN",
        f"G=\"{root}\"; cat > {root}/notas.md <<'FIN' && bash $G/y.sh\nnada\nFIN",
        f"cat a.txt > copia.txt; bash <<'FIN'\n{ORDER}\nFIN",
    ]
    visto = tuple(
        _run(command, transcript, monkeypatch, capsys)[0] for command in commands
    )
    assert visto == (0, 2, 0, 0, 2, 2, 2, 2, 2, 2, 2, 2), f"c-15 {visto}"


def test_425b_c16_fallo_interno_pasa_y_avisa(tmp_path, monkeypatch, capsys):
    """Check that an internal transcript failure passes with two warnings.

    Before: the transcript path is absent.
    During: pending raises internally.
    After: fail-open JSON repeats its warning twice.
    """
    transcript = tmp_path / "missing.jsonl"
    value = _run(ORDER, transcript, monkeypatch, capsys)
    visto = (value[0], value[1].count("no ha podido mirar"), value[2])
    assert visto == (0, 2, ""), f"c-16 {visto}"


def test_425b_c17_integrar_a_mano_pide_cruzar(tmp_path, monkeypatch, capsys):
    """Check that direct integration requests both required sections.

    Before: integrating directly has no canonical section in the transcript.
    During: the hook evaluates the integration command.
    After: both its own activity and the queue-crossing activity are requested.
    """
    transcript = tmp_path / "t.jsonl"
    _transcript(transcript, [])
    value = _run(
        '"$PY" scripts/flight/integrate_ticket.py --ticket X',
        transcript,
        monkeypatch,
        capsys,
    )
    visto = (value[0], re.findall(r"\bA-\d+\b", value[2]))
    assert visto == (2, ["A-12", "A-26"]), f"c-17 {visto}"


def test_425b_c18_programa_de_otro_motor_pasa(outside, monkeypatch, capsys):
    """Check motor, runtime and loose scripts with identical imports.

    Before: identical imports live in a motor, its runtime, and a loose directory.
    During: each script is launched.
    After: only runtime and loose scripts deny.
    """
    transcript = outside / "t.jsonl"
    _transcript(transcript, [])
    motor = outside / "m"
    (motor / "scripts").mkdir(parents=True)
    (motor / ".agent/runtime").mkdir(parents=True)
    loose = outside / "suelto"
    loose.mkdir()
    (motor / "MANIFEST.distribute").write_text("", encoding="utf-8")
    for path in (motor / "scripts/z.py", motor / ".agent/runtime/z.py", loose / "z.py"):
        path.write_text("import registry_ops\n", encoding="utf-8")
    values = [
        _run(
            f"python {(motor / 'scripts/z.py').as_posix()}",
            transcript,
            monkeypatch,
            capsys,
        ),
        _run(
            f"python {(motor / '.agent/runtime/z.py').as_posix()}",
            transcript,
            monkeypatch,
            capsys,
        ),
        _run(f"python {(loose / 'z.py').as_posix()}", transcript, monkeypatch, capsys),
    ]
    visto = (values[0][0], values[1][0], values[2][0])
    assert visto == (0, 2, 2), f"c-18 {visto}"


def test_425b_c19_brief_tr_pide_su_seccion(tmp_path, monkeypatch, capsys):
    """Check brief-tr requires its owning canon section.

    Before: brief-tr is invoked in both option spellings without its text.
    During: the first denial is replayed before repeating the command.
    After: both forms deny until the read, then the original form is silent.
    """
    transcript = tmp_path / "t.jsonl"
    _transcript(transcript, [])
    first_command = '"$PY" scripts/flight/gen_brief_roles.py --tipo brief-tr --out x'
    equal_command = '"$PY" scripts/flight/gen_brief_roles.py --tipo=brief-tr --out x'
    first = _run(first_command, transcript, monkeypatch, capsys)
    equal = _run(equal_command, transcript, monkeypatch, capsys)
    asked = re.findall(r"\bA-\d+\b", first[2])
    text = "\n".join(_read_sed(first[2]))
    _transcript(transcript, [text])
    read = _run(first_command, transcript, monkeypatch, capsys)
    visto = (first[0], asked, equal[0], read[0], read[2])
    assert visto == (2, ["A-10"], 2, 0, ""), f"c-19 {visto}"


def test_425b_c20_asentar_im_pausa_antes(tmp_path, monkeypatch, capsys):
    """Check the IM settlement section requires pause before settle.

    Before: the IM settlement section is loaded from the canonical file.
    During: its IM clause is normalized and the pause-before-settle phrase is matched.
    After: the required pause sentence is the only match.
    """
    path = ROOT / ".agent/rules/common/arranque_coordinadora_agnostica.md"
    whole = path.read_text(encoding="utf-8")
    section = whole.split("## Asentar una IM, TR o VP terminada", 1)[1].split(
        "\n## ", 1
    )[0]
    im = section.split("- IM:", 1)[1].split("- TR:", 1)[0]
    compact = re.sub(r"\s+", " ", im)
    visto = re.findall(
        r"su fila pasa a [A-Z]+ \(«[^»]+»\) [A-Z]+ del settle",
        compact,
    )
    assert visto == [
        "su fila pasa a PAUSADA («Poner en pausa y reanudar una IM o un TR») ANTES del settle"
    ], f"c-20 {visto}"
