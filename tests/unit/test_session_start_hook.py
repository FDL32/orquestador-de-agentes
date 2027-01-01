"""WOT-2026-057b: el hook de SessionStart convierte la NORMA en BARRERA.

Contexto. El prompt de arranque dice que expandir la memoria con `--recall`
"NO es opcional", pero por la propia definicion de este repo eso es una NORMA:
*"Citarlo en un prompt, una skill o este AGENTS.md no es cableado: es una
norma, y una norma depende de que alguien se acuerde"*. Medido en el bucle
L914: `--recall` llevaba COMENTADO en el prompt de bootstrap sin que nadie lo
notara, y la memoria solo entraba automaticamente en `PreCompact` -- es decir,
cuando la sesion ya se estaba quedando sin contexto, nunca al empezar.

Este hook es el mecanismo que faltaba: inyecta el indice de memoria al ABRIR
sesion, sin depender de que el agente ejecute nada.

POLITICA DE FALLO -- fail-OPEN, y es deliberado (objecion BA12-H7 del bucle
L914): un `SessionStart` que fallase cerrado ante un archive corrupto impediria
arrancar *la sesion que vendria a arreglarlo*. Deadlock autoinfligido. Hereda la
politica que `_read_portable_archive` ya declara: degradar el contexto, nunca
romper al llamante. La barrera fail-CLOSED para un archive corrupto es
`validate_observations --strict`, cableada en prepush.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest


_ROOT = Path(__file__).resolve().parent.parent.parent
_HOOK = _ROOT / ".agent" / "hooks" / "session_start_hook.py"


def _hook_module():
    """Carga el hook como modulo importable (in-process) para monkeypatch."""
    spec = importlib.util.spec_from_file_location("ssh_hook_wot_100a", _HOOK)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _set_stdin_bytes(monkeypatch, payload: bytes) -> None:
    """Sustituye `sys.stdin` por uno con `.buffer.read()` que devuelve payload."""

    class _Buffer:
        def read(self, *_args, **_kwargs) -> bytes:
            return payload

    class _Stdin:
        buffer = _Buffer()

    monkeypatch.setattr(sys, "stdin", _Stdin())


def _run(payload: dict, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(_HOOK)],
        input=json.dumps(payload).encode("utf-8"),
        capture_output=True,
        cwd=str(cwd),
    )


def _run_without_git(cwd: Path) -> subprocess.CompletedProcess:
    """Arranque sin git en el PATH: el atraso del motor REAL no se mide.

    WOT-2026-057c. La linea de salud mide tambien el checkout que aloja el hook;
    si va por detras de `origin/main`, su aviso sale delante y el tope recorta lo
    demas. Eso es estado de la maquina, no lo que fijan estas pruebas.
    PATH va VACIO y no ausente: sin la variable, en Linux se buscaria en /bin y
    /usr/bin, y alli esta git.
    """
    return subprocess.run(
        [sys.executable, str(_HOOK)],
        input=json.dumps({"session_id": "t", "hook_event_name": "SessionStart"}).encode(
            "utf-8"
        ),
        capture_output=True,
        cwd=str(cwd),
        env={**os.environ, "PATH": ""},
    )


RAYA = "\u2014"


def _ctx(payload: dict) -> str:
    """`additionalContext` segun el esquema DOCUMENTADO de SessionStart.

    Diseno v6 (2026-10-23): Claude Code solo lee
    `hookSpecificOutput.additionalContext`; el campo en la raiz se descartaba.
    """
    return payload.get("hookSpecificOutput", {}).get("additionalContext", "")


def _settings_hook_code(event: str) -> str:
    """Codigo del comando REAL de `settings.json` para un evento de hook.

    WOT-2026-110a. El DoD exige ejecutar "el comando REAL", y el comando real
    es el wrapper `python -c "<code>"` que Claude Code lanza; aqui se extrae
    `<code>` para lanzarlo con el MISMO interprete del test, en vez de
    depender del `python` que resuelva el PATH.
    """
    settings = json.loads(
        (_ROOT / ".claude" / "settings.json").read_text(encoding="utf-8")
    )
    command = settings["hooks"][event][0]["hooks"][0]["command"]
    prefix = 'python -c "'
    assert command.startswith(prefix) and command.endswith('"'), command[:80]
    return command[len(prefix) : -1]


def _run_settings_hook(
    event: str,
    payload: bytes,
    cwd: Path,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess:
    """Ejecuta el comando REAL del hook con el entorno que reproduce el defecto.

    `PYTHONUTF8` se RETIRA (no se pone a "0"): con `PYTHONUTF8=1` el hijo
    emitiria UTF-8 valido y el fallo dejaria de ser el medido en produccion
    (bytes invalidos), que es lo que el test debe reproducir. `PYTHONIOENCODING`
    se FUERZA a cp1252 porque esa es la codepage del pipe en Windows y la unica
    forma de que la asercion de UTF-8 estricto muerda por el motivo real.
    """
    env = dict(os.environ)
    env.pop("PYTHONUTF8", None)
    env["PYTHONIOENCODING"] = "cp1252"
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, "-c", _settings_hook_code(event)],
        input=payload,
        capture_output=True,
        cwd=str(cwd),
        env=env,
    )


def _destino_with_em_dash_archive(tmp_path: Path) -> Path:
    """Destino sintetico con una leccion que contiene U+2014.

    Dos piezas obligatorias:

    1. `motor_destination_link.json`: el wrapper de settings resuelve el hook
       contra `<destino>/.agent/hooks/...` y, si no existe, contra
       `motor_root`. Sin link, el wrapper imprime "HOOK INACTIVE" y sale 2.
       Se escribe con forward slashes (convencion WOT-2026-104g).
    2. La entrada de archive con U+2014 en `signal`, dentro del tramo que el
       indice no trunca: es el caracter que debe atravesar la serializacion.

    El destino declara UN solo origen local; el loader puede unirlo con el
    archive del motor, y el cupo por origen (`_cap_preserving_origins`)
    garantiza que esta entrada no la expulsa la recencia del motor.
    """
    destino = tmp_path / "destino"
    (destino / ".claude").mkdir(parents=True)
    (destino / ".agent" / "config").mkdir(parents=True)
    (destino / ".agent" / "config" / "motor_destination_link.json").write_text(
        json.dumps({"motor_root": _ROOT.as_posix()}, ensure_ascii=False),
        encoding="utf-8",
    )
    archive = destino / ".agent" / "runtime" / "memory" / "archive"
    archive.mkdir(parents=True)
    entry = {
        "timestamp": "2026-05-07T18:45:00Z",
        "topic": "em-dash-wot-110a",
        "signal": f"antes{RAYA}despues",
        "source": "test",
        "category": "convention",
        "confidence": 0.6,
        "applies_to": "all",
    }
    (archive / "observations.2026-07.jsonl").write_text(
        json.dumps(entry, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return destino


def test_hook_exists_and_is_wired() -> None:
    """El fichero existe Y esta declarado en settings.json.

    Las dos mitades: un hook que existe pero nadie invoca es exactamente la
    "norma disfrazada de barrera" que este ticket cierra.
    """
    assert _HOOK.exists(), f"falta el hook: {_HOOK}"
    settings = json.loads(
        (_ROOT / ".claude" / "settings.json").read_text(encoding="utf-8")
    )
    assert "SessionStart" in settings.get("hooks", {}), (
        "el hook existe pero NADIE lo invoca: sigue siendo una norma"
    )
    wired = json.dumps(settings["hooks"]["SessionStart"])
    assert "session_start_hook.py" in wired


def test_hook_emits_memory_context(tmp_path: Path) -> None:
    """DoD: el hook inyecta el indice de memoria en additionalContext."""
    result = _run({"session_id": "t", "hook_event_name": "SessionStart"}, _ROOT)

    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")[:400]
    payload = json.loads(result.stdout.decode("utf-8", "replace"))
    ctx = _ctx(payload)
    assert "Portable Memory" in ctx or "memory_context.py" in ctx, (
        "el hook no inyecta memoria: su unica razon de ser"
    )


def test_hook_fails_open_on_broken_memory(tmp_path: Path) -> None:
    """BARRERA INVERSA: con la memoria rota, el hook NO bloquea la sesion.

    Es la mitad que mas importa. Un `SessionStart` fail-CLOSED ante un archive
    corrupto impide abrir la sesion que vendria a repararlo.

    MUTACION ALCANZABLE: hacer que el hook propague la excepcion (o devuelva
    exit 2 como los guards de escritura) -> este test cae.
    """
    roto = tmp_path / "destino_roto"
    (roto / ".agent" / "runtime" / "memory" / "archive").mkdir(parents=True)
    (
        roto
        / ".agent"
        / "runtime"
        / "memory"
        / "archive"
        / "observations.2026-07.jsonl"
    ).write_text("{ esto no es json valido\n", encoding="utf-8")
    (roto / ".claude").mkdir()

    result = _run({"session_id": "t", "hook_event_name": "SessionStart"}, roto)

    assert result.returncode == 0, (
        "el hook fallo CERRADO con la memoria rota: eso impide abrir la sesion "
        "que vendria a arreglarla -- deadlock autoinfligido"
    )
    # No basta el rc: el `except` de ultimo recurso del `__main__` lo mantiene
    # en 0 aunque `_load_context` propague, asi que `rc == 0` a secas es un
    # FLOOR ASSERTION -- medido, la mutacion fail-closed lo dejaba verde. El
    # discriminante es que el hook siga ENTREGANDO la puerta de expansion: ese
    # texto solo se emite por la ruta degradada de `main()`, no por el catch
    # final, que devuelve contexto vacio.
    payload = json.loads(result.stdout.decode("utf-8", "replace"))
    assert "--recall" in _ctx(payload), (
        "el hook degrado hasta perder la instruccion de expansion: un arranque "
        "sin memoria DEBE seguir diciendo como recuperarla"
    )


def test_hook_anchors_memory_at_the_root_it_runs_in(tmp_path: Path) -> None:
    """DoD: el hook ancla la memoria en el root DONDE CORRE, no en el motor.

    Medido en la ruta productiva (2026-08-17): ejecutado desde el destino y sin
    `AGENT_PROJECT_ROOT`, el loader resolvia al MOTOR (207 entradas) en vez de
    al destino (342 = 135 locales + 207 del motor), asi que el indice perdia
    las lecciones locales -- entre ellas las de topologia motor/destino, que son
    justo las que necesita quien opera alli.

    Es la asimetria INVERSA de D1: alli se perdia el motor, aqui el destino.

    MUTACION ALCANZABLE: quitar el anclaje del root -> el canario local
    desaparece del contexto y el assert cae.
    """
    destino = tmp_path / "destino"
    (destino / ".claude").mkdir(parents=True)
    archive = destino / ".agent" / "runtime" / "memory" / "archive"
    archive.mkdir(parents=True)
    (archive / "observations.2026-07.jsonl").write_text(
        json.dumps(
            {
                "id": "obs-canary-solo-de-este-destino",
                "timestamp": "2026-07-28T00:00:00+00:00",
                "topic": "canario-local",
                "signal": "CANARIO-LOCAL-DEL-DESTINO",
                "source": "test",
                "source_ticket": "WOT-2026-057b",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    result = _run({"session_id": "t", "hook_event_name": "SessionStart"}, destino)

    assert result.returncode == 0
    ctx = _ctx(json.loads(result.stdout.decode("utf-8", "replace")))
    assert "CANARIO-LOCAL-DEL-DESTINO" in ctx, (
        "el hook no vio el archive del root donde corre: resolvio a otra raiz y "
        "perdio las lecciones locales"
    )


def test_launcher_is_the_dedicated_fail_open_generator_not_mute() -> None:
    """El LANZADOR de SessionStart es fail-OPEN por diseno (WOT-2026-058a),
    pero NUNCA mudo -- su aviso debe NOMBRAR la causa.

    SUPERSEDE la version anterior de este test (que exigia `sys.exit(2)`
    aqui): esa era la politica de TODOS los demas lanzadores de hooks, pero
    una decision del usuario (2026-10-25) hizo a `SessionStart` la UNICA
    excepcion -- un destino nuevo sin hooks copiados debe poder abrir sesion
    igual, con un aviso visible en vez de un `rc=2` que bloquea el arranque
    entero. La leccion original (no enmascarar silenciosamente un hook
    ausente) sigue viva: este test prueba que el NUEVO lanzador fail-open
    sigue siendo VISIBLE (nombra el fichero ausente), a diferencia de la
    regresion que motivo la suite roja de 2026-08-17 (`sys.exit(0)` MUDO,
    sin diagnostico). Evidencia de comportamiento por subprocess (ambas
    ramas) vive en `tests/unit/test_claude_guard_entry.py::
    TestCanonicalSessionStartCommand`.

    MUTACION ALCANZABLE: devolver el comando al generador fail-closed
    generico (`canonical_command_for`) -> cae el primer assert; vaciar el
    aviso a un `sys.exit(0)` mudo -> cae el segundo.
    """
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "cge", _ROOT / ".agent" / "hooks" / "claude_guard_entry.py"
    )
    cge = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cge)

    settings = json.loads(
        (_ROOT / ".claude" / "settings.json").read_text(encoding="utf-8")
    )
    command = settings["hooks"]["SessionStart"][0]["hooks"][0]["command"]

    assert command == cge.canonical_session_start_command(), (
        "el lanzador de SessionStart no es el generador fail-open dedicado"
    )
    assert "session_start_hook.py" in command, (
        "el aviso de fallo debe NOMBRAR el fichero ausente, nunca un "
        "sys.exit(0) mudo indistinguible de un arranque sano"
    )
    assert "sys.exit(2)" not in command, (
        "SessionStart ya no debe bloquear el arranque cuando el hook falta "
        "(WOT-2026-058a); un sys.exit(2) aqui seria la politica antigua"
    )


def test_hook_from_the_motor_also_loads_its_dogfooding_workspace(
    tmp_path: Path,
) -> None:
    """DoD: abrir sesion EN EL MOTOR no puede perder la memoria del destino.

    Medido en la ruta productiva (2026-08-17), y es la asimetria INVERSA de D1:

        cwd=DESTINO -> declara 342 | trae lecciones del destino: SI
        cwd=MOTOR   -> declara 207 | trae lecciones del destino: NO

    Un agente que abre sesion en el motor -- el caso normal cuando se programa el
    MOTOR -- perdia las 135 entradas del destino, incluidas las 14 de TOPOLOGIA
    motor/destino que son las unicas que explican donde vive cada cosa. Arreglar
    la ceguera en un sentido y dejarla en el otro no es arreglarla.

    El mecanismo NO se inventa aqui: `.agent/config/motor_workspace.txt` ya
    existe (WOT-2026-053h) y declara el workspace de dogfooding del motor como
    un NOMBRE resuelto contra `parent(motor_root)` -- deliberadamente un nombre y
    no una ruta absoluta, para no pinear la maquina. El hook solo lo LEE.

    MUTACION ALCANZABLE: quitar la lectura de `motor_workspace.txt` -> el canario
    del workspace desaparece y el assert cae.
    """
    motor = tmp_path / "motor_fixture"
    workspace = tmp_path / "workspace_fixture"
    (motor / ".claude").mkdir(parents=True)
    (motor / ".agent" / "config").mkdir(parents=True)
    (motor / ".agent" / "runtime" / "memory" / "archive").mkdir(parents=True)
    (workspace / ".agent" / "runtime" / "memory" / "archive").mkdir(parents=True)

    (motor / ".agent" / "config" / "motor_workspace.txt").write_text(
        "# comentario que el contrato manda saltar\nworkspace_fixture\n",
        encoding="utf-8",
    )
    # El link del workspace hacia su motor: es lo que permite al loader UNIR los
    # dos archives. Un motor real y su workspace de dogfooding siempre lo tienen
    # (lo escribe el instalador); omitirlo haria del fixture un caso imposible.
    (workspace / ".agent" / "config").mkdir(parents=True)
    (workspace / ".agent" / "config" / "motor_destination_link.json").write_text(
        json.dumps(
            {
                "motor_root": str(motor),
                "destination_root": str(workspace),
                "destination_id": "workspace_fixture",
                "ticket_prefix": "WOT",
            }
        ),
        encoding="utf-8",
    )

    def _entry(canary: str, topic: str) -> str:
        return (
            json.dumps(
                {
                    "id": f"obs-{topic}",
                    "timestamp": "2026-07-28T00:00:00+00:00",
                    "topic": topic,
                    "signal": canary,
                    "source": "test",
                    "source_ticket": "WOT-2026-057b",
                }
            )
            + "\n"
        )

    (motor / ".agent/runtime/memory/archive/observations.2026-07.jsonl").write_text(
        _entry("CANARIO-DEL-MOTOR", "solo-motor"), encoding="utf-8"
    )
    (workspace / ".agent/runtime/memory/archive/observations.2026-07.jsonl").write_text(
        _entry("CANARIO-DEL-WORKSPACE", "solo-workspace"), encoding="utf-8"
    )

    result = _run({"session_id": "t", "hook_event_name": "SessionStart"}, motor)

    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")[:300]
    ctx = _ctx(json.loads(result.stdout.decode("utf-8", "replace")))
    assert "CANARIO-DEL-MOTOR" in ctx, "el hook perdio la memoria del propio motor"
    assert "CANARIO-DEL-WORKSPACE" in ctx, (
        "abriendo en el MOTOR se pierde la memoria del workspace de dogfooding: "
        "es la ceguera de D1 con el signo invertido"
    )


def test_m2_dogfooding_workspace_resolves_motor_root_in_clean_subprocess(
    tmp_path: Path,
) -> None:
    """M2: el hook resuelve el destino pareado desde un subproceso limpio (sin PYTHONPATH).

    Reproduce la topologia T3 dentro de ``tmp_path`` sin ``motor_workspace.txt``:
    motor = ``tmp_path/wt/repo/rama`` (con ``.claude/``),
    destino = ``tmp_path/wt/repo_workspace/rama`` con
    ``.agent/config/motor_destination_link.json`` cuyo ``motor_root`` apunta al motor.

    Se invoca con ``-I`` (modo isolated): ni ``PYTHONPATH`` ni ``cwd`` estan
    en ``sys.path`` del hijo, asi que ``bus`` solo es importable si el hook
    inserta la raiz del motor mediante ``_motor_root`` + ``sys.path.insert``.

    Asserts: rc 0, ``CANARIO-DEL-MOTOR`` y ``CANARIO-DEL-DESTINO`` en el
    ``additionalContext``.

    MUTACION ALCANZABLE: cambiar ``(root)`` por ``(_motor_root(root))`` en
    la llamada a ``resolve_paired_destination`` dentro de ``_dogfooding_workspace``
    -> este test cae (el resolvedor recibe el motor errado).
    """
    import sys

    motor = tmp_path / "wt" / "repo" / "rama"
    destino = tmp_path / "wt" / "repo_workspace" / "rama"

    # Estructura del motor
    (motor / ".claude").mkdir(parents=True)
    (motor / ".agent" / "config").mkdir(parents=True)
    (motor / ".agent" / "runtime" / "memory" / "archive").mkdir(parents=True)

    # Estructura del destino (sin motor_workspace.txt en el motor)
    (destino / ".claude").mkdir(parents=True)
    (destino / ".agent" / "config").mkdir(parents=True)
    (destino / ".agent" / "runtime" / "memory" / "archive").mkdir(parents=True)
    (destino / ".agent" / "config" / "motor_destination_link.json").write_text(
        json.dumps(
            {
                "motor_root": str(motor),
                "destination_root": str(destino),
                "destination_id": "rama",
                "ticket_prefix": "WOT",
            }
        ),
        encoding="utf-8",
    )

    def _entry(canary: str, topic: str) -> str:
        return (
            json.dumps(
                {
                    "id": f"obs-{topic}",
                    "timestamp": "2026-07-28T00:00:00+00:00",
                    "topic": topic,
                    "signal": canary,
                    "source": "test",
                    "source_ticket": "WOT-2026-127d",
                }
            )
            + "\n"
        )

    (
        motor
        / ".agent"
        / "runtime"
        / "memory"
        / "archive"
        / "observations.2026-07.jsonl"
    ).write_text(_entry("CANARIO-DEL-MOTOR", "solo-motor"), encoding="utf-8")
    (
        destino
        / ".agent"
        / "runtime"
        / "memory"
        / "archive"
        / "observations.2026-07.jsonl"
    ).write_text(_entry("CANARIO-DEL-DESTINO", "solo-destino"), encoding="utf-8")

    payload = json.dumps({"session_id": "t", "hook_event_name": "SessionStart"}).encode(
        "utf-8"
    )
    result = subprocess.run(
        [sys.executable, "-I", str(_HOOK)],
        input=payload,
        capture_output=True,
        cwd=str(motor),
    )

    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")[:400]
    ctx = _ctx(json.loads(result.stdout.decode("utf-8", "replace")))
    assert "CANARIO-DEL-MOTOR" in ctx, (
        "el hook en subprocess limpio no vio la memoria del motor"
    )
    assert "CANARIO-DEL-DESTINO" in ctx, (
        "el hook en subprocess limpio no vio la memoria del destino pareado"
    )


def test_hook_with_corrupt_paired_link_still_delivers_motor_memory(
    tmp_path: Path,
) -> None:
    """N3: hook con link corrupto ([]) degrade a motor-only sin _LOAD_FAILED.

    Topologia T3: motor = tmp_path/wt/repo/rama,
    destino = tmp_path/wt/repo_workspace/rama con
    .agent/config/motor_destination_link.json = []. Se invoca con ``-I``.

    Asserts: rc 0, ``CANARIO-DEL-MOTOR`` in ctx, ``_LOAD_FAILED`` NOT in ctx.
    """
    import sys

    motor = tmp_path / "wt" / "repo" / "rama"
    destino = tmp_path / "wt" / "repo_workspace" / "rama"

    (motor / ".claude").mkdir(parents=True)
    (motor / ".agent" / "config").mkdir(parents=True)
    (motor / ".agent" / "runtime" / "memory" / "archive").mkdir(parents=True)
    (destino / ".claude").mkdir(parents=True)
    (destino / ".agent" / "config").mkdir(parents=True)
    (destino / ".agent" / "runtime" / "memory" / "archive").mkdir(parents=True)
    (destino / ".agent" / "config" / "motor_destination_link.json").write_text(
        "[]\n",
        encoding="utf-8",
    )

    (
        motor
        / ".agent"
        / "runtime"
        / "memory"
        / "archive"
        / "observations.2026-07.jsonl"
    ).write_text(
        json.dumps(
            {
                "id": "obs-motor",
                "timestamp": "2026-07-28T00:00:00+00:00",
                "topic": "solo-motor",
                "signal": "CANARIO-DEL-MOTOR",
                "source": "test",
                "source_ticket": "WOT-2026-127d",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    payload = json.dumps({"session_id": "t", "hook_event_name": "SessionStart"}).encode(
        "utf-8"
    )
    result = subprocess.run(
        [sys.executable, "-I", str(_HOOK)],
        input=payload,
        capture_output=True,
        cwd=str(motor),
    )

    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")[:400]
    ctx = _ctx(json.loads(result.stdout.decode("utf-8", "replace")))
    assert "CANARIO-DEL-MOTOR" in ctx, (
        "con link corrupto, el hook debe entregar la memoria del motor"
    )
    assert "NO se pudo cargar" not in ctx, (
        "no debe aparecer el literal de fallo de carga con link corrupto"
    )


def test_m2_dogfooding_workspace_imports_bus_in_isolated_process(
    tmp_path: Path,
) -> None:
    """M2: _dogfooding_workspace isola la insercion de sys.path del motor.

    El test anterior (test_m2_dogfooding_workspace_resolves_motor_root_in_clean_subprocess)
    ejecuta el hook ENTERO: otras secciones (roles :327, _load_context :518, :571)
    tambien insertan la raiz del motor en sys.path, asi que el test no aislaba
    _dogfooding_workspace. Este test llama a _dogfooding_workspace de forma directa
    via un subprocess limpio con -I (el cwd y el directorio del script NO estan
    en sys.path), de modo que la unica forma de que bus se importe es que
    _dogfooding_workspace haga la insercion.

    MUTACION ALCANZABLE: borrar las dos lineas de sys.path.insert en
    _dogfooding_workspace -> este test cae (ImportError -> devuelve None).
    """
    import sys

    motor = tmp_path / "wt" / "repo" / "rama"
    destino = tmp_path / "wt" / "repo_workspace" / "rama"

    # Estructura del motor
    (motor / ".claude").mkdir(parents=True)
    (motor / ".agent" / "config").mkdir(parents=True)

    # Estructura del destino con link al motor
    (destino / ".claude").mkdir(parents=True)
    (destino / ".agent" / "config").mkdir(parents=True)
    (destino / ".agent" / "config" / "motor_destination_link.json").write_text(
        json.dumps({"motor_root": str(motor)}),
        encoding="utf-8",
    )

    code = (
        "import importlib.util, sys\n"
        "from pathlib import Path\n"
        "assert 'bus' not in sys.modules\n"
        "spec = importlib.util.spec_from_file_location('h', sys.argv[1])\n"
        "h = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(h)\n"
        "print(h._dogfooding_workspace(Path(sys.argv[2])))\n"
    )

    result = subprocess.run(
        [sys.executable, "-I", "-c", code, str(_HOOK), str(motor)],
        capture_output=True,
        text=True,
        cwd=str(tmp_path),
    )

    assert result.returncode == 0, result.stderr[:400]
    assert Path(result.stdout.strip()).resolve() == destino.resolve(), (
        "sin la insercion de sys.path de _dogfooding_workspace, bus no se importa "
        "y se devuelve None; con la insercion, resolve_paired_destination devuelve el destino"
    )


def test_057b_dogfooding_workspace_rejects_paths_and_non_workspaces(
    tmp_path: Path,
) -> None:
    """DoD: el declarante acepta un NOMBRE de workspace, no cualquier directorio.

    Medido en el bucle L917 (BA41): el unico predicado era `is_dir()`, asi que
    aceptaba cualquier cosa que existiera --

        'basura'     -> <tmp>/basura        ACEPTADO (existe, no es workspace)
        '../..'      -> <tmp>/../..         ACEPTADO (traversal)
        'C:/Windows' -> C:/Windows          ACEPTADO (ruta absoluta: en Windows
                                            `Path(a) / 'C:/x'` DESCARTA la izquierda)

    El tercero es el mas probable: el fichero pide un NOMBRE y su propio
    comentario tiene que explicarlo, asi que escribir una ruta es el error de
    tipeo natural. Y el daño no es teorico: `_load_context` hace asignacion
    DIRECTA de `AGENT_PROJECT_ROOT` al ancla, asi que un ancla basura deja al
    agente arrancando SIN memoria -- el fallo que este hook existe para eliminar,
    causado por una linea mal escrita en un fichero que nadie validaba.

    MUTACION ALCANZABLE: volver al `is_dir()` desnudo -> los tres vuelven a
    aceptarse y el test cae.
    """
    import importlib.util

    spec = importlib.util.spec_from_file_location("h", _HOOK)
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)

    motor = tmp_path / "motor"
    (motor / ".agent" / "config").mkdir(parents=True)
    (tmp_path / "basura").mkdir()
    decl = motor / ".agent" / "config" / "motor_workspace.txt"

    for nombre in ("basura", "../..", "C:/Windows", "sub/dir", ""):
        decl.write_text(nombre + "\n", encoding="utf-8")
        assert hook._dogfooding_workspace(motor) is None, (
            f"acepto {nombre!r}: el declarante toma un NOMBRE de workspace "
            "hermano, no una ruta ni un directorio cualquiera"
        )

    # CONTROL POSITIVO: un workspace REAL (con `.agent/`) si se acepta. Sin esta
    # mitad, un `return None` incondicional pasaria los asserts de arriba.
    ws = tmp_path / "workspace_real"
    (ws / ".agent").mkdir(parents=True)
    decl.write_text("workspace_real\n", encoding="utf-8")
    assert hook._dogfooding_workspace(motor) == ws


def test_089e_hook_shows_the_memory_health_of_both_roots(tmp_path: Path) -> None:
    """WOT-2026-089e (P0): el arranque muestra el estado de memoria, motor y destino.

    El disparador de la optimizacion de memoria era prosa opcional; este hook es lo
    unico que se ejecuta solo en cada arranque. Un destino sintetico con 600 lineas
    de ruido tiene que aparecer como tal (hermetico respecto al L1 real del motor).

    MUTACION ALCANZABLE: quitar `_health_line` de `main` -> este test cae.
    """
    destino = tmp_path / "destino"
    mem = destino / ".agent" / "runtime" / "memory"
    mem.mkdir(parents=True)
    (destino / ".claude").mkdir()
    (mem / "MEMORY.md").write_text("# MEMORY\n", encoding="utf-8")
    noise = {
        "topic": "tool_usage",
        "signal": "Tool view_file called",
        "source": "post_tool_hook",
    }
    (mem / "observations.jsonl").write_text(
        "".join(json.dumps(noise) + "\n" for _ in range(600)), encoding="utf-8"
    )

    result = _run_without_git(destino)

    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")[:400]
    ctx = _ctx(json.loads(result.stdout.decode("utf-8", "replace")))
    assert "Salud de la memoria:" in ctx
    assert "motor: L1" in ctx
    assert "destino: L1 600 entradas (ruido 600)" in ctx
    assert "DISPARA (d)" in ctx
    assert "memory_optimization.md" in ctx


def test_089e_the_health_line_is_fail_open(tmp_path: Path) -> None:
    """Si la medicion no puede ejecutarse, el arranque sigue entregando la memoria.

    Un motor declarado en el link que no tiene `check_memory_health.py` no puede
    romper ni callar el hook: sin linea de salud y con la puerta de expansion.
    """
    destino = tmp_path / "destino"
    (destino / ".agent" / "config").mkdir(parents=True)
    (destino / ".claude").mkdir()
    falso_motor = tmp_path / "motor_sin_scripts"
    falso_motor.mkdir()
    (destino / ".agent" / "config" / "motor_destination_link.json").write_text(
        json.dumps({"motor_root": str(falso_motor)}), encoding="utf-8"
    )

    result = _run({"session_id": "t", "hook_event_name": "SessionStart"}, destino)

    assert result.returncode == 0
    ctx = _ctx(json.loads(result.stdout.decode("utf-8", "replace")))
    assert "--recall" in ctx
    assert "Salud de la memoria" not in ctx


def _destino_health_part(destino: Path) -> str:
    """Tramo `destino: ...` de la linea de salud (hermetico respecto al motor real).

    La linea une las raices con "; " y ningun aviso contiene ";" (lo fija
    `test_layer_warning_never_recommends_a_command_or_the_optimization`).
    """
    result = _run_without_git(destino)
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")[:400]
    ctx = _ctx(json.loads(result.stdout.decode("utf-8", "replace")))
    line = next(ln for ln in ctx.splitlines() if ln.startswith("Salud de la memoria:"))
    return next(p for p in line.split("; ") if "destino:" in p)


def _destino_with_l1(tmp_path: Path) -> Path:
    destino = tmp_path / "destino"
    mem = destino / ".agent" / "runtime" / "memory"
    mem.mkdir(parents=True)
    (destino / ".claude").mkdir()
    lesson = {
        "id": "obs-x",
        "topic": "t",
        "signal": "leccion valida larga",
        "source": "s",
    }
    (mem / "observations.jsonl").write_text(json.dumps(lesson) + "\n", encoding="utf-8")
    return destino


def test_layer_warning_reaches_the_cold_agent_when_l2_l3_are_missing(tmp_path) -> None:
    """El aviso de capas llega al contexto de arranque cuando faltan L2/L3.

    MUTACION ALCANZABLE: quitar el bucle `for warning in measure.get("warnings")` de
    `_health_line` -> este test cae.
    """
    part = _destino_health_part(_destino_with_l1(tmp_path))
    assert " - AVISO: " in part
    assert "L2/L3" in part


def test_layer_warning_is_silent_in_the_hook_when_l2_l3_exist(tmp_path) -> None:
    """Control negativo: con L2 y L3 presentes la linea de salud no lleva aviso."""
    destino = _destino_with_l1(tmp_path)
    mem = destino / ".agent" / "runtime" / "memory"
    (mem / "memory_rules.md").write_text("#### R-001\ntexto\n", encoding="utf-8")
    (mem / "memory_profile.md").write_text("# Perfil\n", encoding="utf-8")
    part = _destino_health_part(destino)
    assert "AVISO" not in part
    assert part.startswith("destino: L1 1 entradas")


# --------------------------------------------------------------------------- #
# WOT-2026-098b: la seccion de roles de capa, DESPUES de la memoria, sin romper
# el contrato fail-open del hook. El agente en frio debe poder descubrir el
# backend/modelo de orchestrator/manager/revisor/builder desde el arranque.
# --------------------------------------------------------------------------- #


def _valid_agents_config(with_role_mapping: bool = True) -> dict:
    """agents.json minimo que PASA `load_agents_config` (schema 1.4)."""
    backends = {
        name: {
            "executable": name,
            "args": ["run"],
            "discovery": {"method": "path_only"},
        }
        for name in ("opencode", "nan_api", "claude")
    }
    cfg: dict = {
        "schema_version": "1.4",
        "backends": backends,
        "role_assignments": {"BUILDER": "opencode"},
        "role_models": {
            "BUILDER": "nan/deepseek-v4-flash",
            "MANAGER": None,
            "REVISOR": "nan/glm5.3-flash",
        },
    }
    if with_role_mapping:
        cfg["role_mapping"] = {
            "orchestrator": {"backend": "claude"},
            "manager": {"backend": "opencode", "model": "openai/gpt-5.5"},
            "revisor": {"backend": "nan_api", "model": "nan/glm5.3-flash"},
            "builder": {"backend": "opencode"},
        }
    return cfg


def _destino_with_config(tmp_path: Path, config: dict | None, name: str = "destino"):
    destino = tmp_path / name
    (destino / ".claude").mkdir(parents=True)
    if config is not None:
        cfg_dir = destino / ".agent" / "config"
        cfg_dir.mkdir(parents=True)
        (cfg_dir / "agents.json").write_text(
            config if isinstance(config, str) else json.dumps(config),
            encoding="utf-8",
        )
    return destino


def test_098b_injects_role_mapping_after_memory(tmp_path: Path) -> None:
    """DoD (c): el hook inyecta el backend/modelo de cada rol de capa, tras la memoria.

    El destino declara `role_mapping` (incluido `revisor`) y el hook debe exponerlo
    resuelto. MUTACION: quitar `_role_section(root)` de `main()` -> no hay bloque
    "Roles del sistema" y el assert cae.
    """
    destino = _destino_with_config(tmp_path, _valid_agents_config())

    result = _run({"session_id": "t", "hook_event_name": "SessionStart"}, destino)

    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")[:400]
    ctx = _ctx(json.loads(result.stdout.decode("utf-8", "replace")))
    assert "Roles del sistema" in ctx
    assert "revisor: backend=nan_api, modelo=nan/glm5.3-flash" in ctx
    assert "builder: backend=opencode" in ctx
    # DESPUES de la memoria: la puerta de expansion (hint) precede a los roles.
    assert ctx.index("--recall") < ctx.index("Roles del sistema")


def test_098b_omits_section_when_agents_json_absent(tmp_path: Path) -> None:
    """DoD (e): sin `agents.json` el hook sigue en exit 0 con la memoria intacta.

    MUTACION: si la seccion nueva PROPAGARA la excepcion (en vez de capturarla),
    `main()` degradaria al catch final (contexto vacio) y `--recall` desapareceria.
    """
    destino = _destino_with_config(tmp_path, None)

    result = _run({"session_id": "t", "hook_event_name": "SessionStart"}, destino)

    assert result.returncode == 0
    ctx = _ctx(json.loads(result.stdout.decode("utf-8", "replace")))
    assert "--recall" in ctx
    assert "Roles del sistema" not in ctx


def test_098b_omits_section_when_agents_json_corrupt(tmp_path: Path) -> None:
    """DoD (e): JSON invalido -> seccion omitida, arranque y memoria intactos."""
    destino = _destino_with_config(tmp_path, "{ esto no es json valido")

    result = _run({"session_id": "t", "hook_event_name": "SessionStart"}, destino)

    assert result.returncode == 0
    ctx = _ctx(json.loads(result.stdout.decode("utf-8", "replace")))
    assert "--recall" in ctx
    assert "Roles del sistema" not in ctx


def test_098b_omits_section_when_role_mapping_missing(tmp_path: Path) -> None:
    """DoD (e): agents.json valido SIN `role_mapping` -> seccion omitida, exit 0."""
    destino = _destino_with_config(
        tmp_path, _valid_agents_config(with_role_mapping=False)
    )

    result = _run({"session_id": "t", "hook_event_name": "SessionStart"}, destino)

    assert result.returncode == 0
    ctx = _ctx(json.loads(result.stdout.decode("utf-8", "replace")))
    assert "--recall" in ctx
    assert "Roles del sistema" not in ctx


# --------------------------------------------------------------------------- #
# Fase 0 + Via A (M4/M5 integration, 2026-10-15): la norma de invocacion
# "contrato citado => leelo ENTERO antes de actuar" (M4) y "exit code real,
# nunca $? tras un pipe" (M5) vivia SOLO dentro de
# orchestrator_launch_builder.md:327-383, un prompt de Builder que un agente
# operando una herramienta con contrato propio desde chat normal (fuera del
# flujo Builder) nunca carga. Esta seccion la inyecta el hook SIEMPRE, leida
# EN VIVO desde el prompt fuente -- nunca se OMITE como roles/salud, porque
# la norma aplica aunque la lectura falle (cae a su propio fallback).
# --------------------------------------------------------------------------- #


def test_m4_m5_section_present_after_memory_with_live_content(
    tmp_path: Path,
) -> None:
    """DoD (a): el hook inyecta M4/M5, leidos EN VIVO del prompt fuente.

    Sin `motor_destination_link.json`, `_motor_root` cae al motor que aloja
    el propio hook (este repo) -- su `orchestrator_launch_builder.md` real
    SI contiene M4/M5, asi que el contenido debe ser el LITERAL del fichero,
    no el fallback.
    """
    destino = _destino_with_config(tmp_path, None)

    result = _run({"session_id": "t", "hook_event_name": "SessionStart"}, destino)

    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")[:400]
    ctx = _ctx(json.loads(result.stdout.decode("utf-8", "replace")))
    assert "lectura en vivo de prompts/orchestrator_launch_builder.md" in ctx
    assert "M4. Validador o CONTRATO citado" in ctx
    assert "M5. Exit code REAL" in ctx
    assert "nunca `$?` tras una tuberia" in ctx
    # DESPUES de memoria y de cualquier seccion de roles (aqui ausente).
    assert ctx.index("--recall") < ctx.index("M4. Validador o CONTRATO citado")


def test_m4_m5_section_falls_back_when_source_prompt_absent(
    tmp_path: Path,
) -> None:
    """MUTACION ALCANZABLE: si la lectura en vivo no encuentra el prompt
    fuente (motor_root resuelto apunta a un directorio sin `prompts/`), la
    seccion cae al fallback -- NUNCA se omite, a diferencia de roles/salud.
    """
    destino = tmp_path / "destino"
    (destino / ".claude").mkdir(parents=True)
    (destino / ".agent" / "config").mkdir(parents=True)
    falso_motor = tmp_path / "motor_sin_prompts"
    falso_motor.mkdir()
    (destino / ".agent" / "config" / "motor_destination_link.json").write_text(
        json.dumps({"motor_root": str(falso_motor)}), encoding="utf-8"
    )

    result = _run({"session_id": "t", "hook_event_name": "SessionStart"}, destino)

    assert result.returncode == 0
    ctx = _ctx(json.loads(result.stdout.decode("utf-8", "replace")))
    assert "--recall" in ctx
    assert "Contratos de invocacion (M4/M5)" in ctx
    assert "lectura en vivo" not in ctx
    assert "no resoluble en este arranque" in ctx


def test_m4_m5_section_always_present_even_when_roles_omitted(
    tmp_path: Path,
) -> None:
    """La seccion M4/M5 NUNCA se omite, a diferencia de WOT-2026-098b (roles),
    que si se omite sin `agents.json`. Mismo destino, dos contratos distintos.
    """
    destino = _destino_with_config(tmp_path, None)

    result = _run({"session_id": "t", "hook_event_name": "SessionStart"}, destino)

    assert result.returncode == 0
    ctx = _ctx(json.loads(result.stdout.decode("utf-8", "replace")))
    assert "Roles del sistema" not in ctx
    assert "M4. Validador o CONTRATO citado" in ctx


# --------------------------------------------------------------------------- #
# _print_context_safely (encoding hardening, 2026-10-15): un SOLO caracter no
# codificable en la codepage del terminal (medido: Windows cp1252 + una "o"
# cirilica corrupta en observations.2026-07.jsonl) no debe vaciar TODO el
# contexto (memoria + salud + roles + M4/M5) via el fail-open absoluto de
# __main__. Debe degradar el CARACTER, no la sesion entera.
# --------------------------------------------------------------------------- #


def test_print_context_safely_falls_back_on_unencodable_char(
    monkeypatch, capsys
) -> None:
    """La rama de reintento `backslashreplace` sigue cubierta.

    WOT-2026-110a: con `ensure_ascii=True` el payload ya es ASCII, asi que un
    stdout cp1252 real NO fallaria por un caracter no codificable. El fake
    fuerza el `UnicodeEncodeError` para mantener la rama cubierta (el DoD la
    exige conservada); el recorrido de un caracter REAL hasta la salida lo
    prueba `test_real_session_start_command_emits_ascii_with_cp1252_forced`.

    MUTACION ALCANZABLE: quitar el `try/except` de `_print_context_safely` ->
    la excepcion sale del hook y este test cae.
    """
    import importlib
    import sys as _sys

    sys_path_hooks = str(_HOOK.parent)
    if sys_path_hooks not in _sys.path:
        _sys.path.insert(0, sys_path_hooks)
    hook_module = importlib.import_module("session_start_hook")

    class _FakeStdoutBuffer:
        def __init__(self):
            self._written = b""

        def write(self, data):
            self._written += data

    class _FakeStdout:
        encoding = "cp1252"

        def __init__(self):
            self.buffer = _FakeStdoutBuffer()

        def write(self, data):
            # Fuerza el fallo que el contrato exige seguir cubriendo: un
            # stdout cuya codificacion no admite NI el payload escapado.
            raise UnicodeEncodeError(self.encoding, data, 0, 1, "simulado")

        def flush(self):
            pass

    fake_stdout = _FakeStdout()
    monkeypatch.setattr(hook_module.sys, "stdout", fake_stdout)

    # "o" cirilica (U+043E): no representable en cp1252.
    context_with_cyrillic = "texto normal canonic" + "\u043e" + "o mas texto"

    hook_module._print_context_safely(context_with_cyrillic)

    written = fake_stdout.buffer._written
    assert isinstance(written, bytes)
    assert rb"\u043e" in written
    assert b"texto normal canonic" in written
    assert all(byte < 0x80 for byte in written), (
        "la rama de reintento debe emitir ASCII, nunca bytes de la codepage"
    )


def test_print_context_safely_passes_through_ascii_unchanged(capsys) -> None:
    """Control negativo: un contexto puramente ASCII no activa el fallback,
    y `print()` normal funciona (misma ruta que hoy, sin regresion)."""
    import importlib
    import sys as _sys

    sys_path_hooks = str(_HOOK.parent)
    if sys_path_hooks not in _sys.path:
        _sys.path.insert(0, sys_path_hooks)
    hook_module = importlib.import_module("session_start_hook")

    hook_module._print_context_safely("solo texto ascii, nada raro aqui")

    out = capsys.readouterr().out
    assert "solo texto ascii, nada raro aqui" in out


def test_hook_survives_unencodable_memory_entry_end_to_end(
    tmp_path: Path,
) -> None:
    """Integracion real: el hook completo, invocado como subproceso con
    PYTHONIOENCODING=cp1252 (reproduce Windows sin terminal UTF-8), debe
    emitir el contexto completo (memoria + M4/M5) aunque el archive portable
    contenga un caracter no codificable -- NO debe degradar a
    `additionalContext: ""`, que es el bug original medido en produccion.
    """
    import os

    destino = tmp_path / "destino"
    (destino / ".claude").mkdir(parents=True)
    archive_dir = destino / ".agent" / "runtime" / "memory" / "archive"
    archive_dir.mkdir(parents=True)
    corrupt_entry = {
        "timestamp": "2026-05-07T18:45:00Z",
        "topic": "test-entry",
        "signal": "texto con caracter corrupto: canonic" + "\u043e" + "o",
        "source": "test",
        "category": "convention",
        "confidence": 0.6,
        "applies_to": "all",
    }
    (archive_dir / "observations.2026-07.jsonl").write_text(
        json.dumps(corrupt_entry, ensure_ascii=False) + "\n", encoding="utf-8"
    )

    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "cp1252"
    result = subprocess.run(
        [sys.executable, str(_HOOK)],
        input=json.dumps({"session_id": "t", "hook_event_name": "SessionStart"}).encode(
            "utf-8"
        ),
        capture_output=True,
        cwd=str(destino),
        env=env,
    )

    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")[:400]
    ctx = _ctx(json.loads(result.stdout.decode("utf-8", "replace")))
    assert ctx != "", (
        "BUG ORIGINAL: el contexto se vacio por completo por un solo "
        "caracter no codificable -- perdida total de memoria/M4/M5"
    )
    assert "--recall" in ctx
    assert "M4. Validador o CONTRATO citado" in ctx


# WOT-2026-110a (2026-10-21): el hardening de 2026-10-15 reaccionaba al
# UnicodeEncodeError pero SEGUIA emitiendo bytes de la codepage del pipe. Este
# test ejecuta el COMANDO REAL de settings.json con el entorno que reproduce el
# defecto y exige las tres cosas a la vez: ASCII, UTF-8 estricto y caracter
# original tras `json.loads`.


def test_real_session_start_command_emits_ascii_with_cp1252_forced(
    tmp_path: Path,
) -> None:
    """DoD WOT-2026-110a: el comando REAL de SessionStart emite SOLO ASCII.

    Medido 2026-10-21 antes del fix: con cwd=destino, `PYTHONUTF8` retirado y
    `PYTHONIOENCODING=cp1252`, una raya (U+2014) del archive salia como el byte
    0x97 y `stdout.decode("utf-8")` fallaba.

    MUTACION ALCANZABLE: `ensure_ascii=False` en `_print_context_safely` ->
    reaparece el byte 0x97 y caen las tres aserciones.
    """
    destino = _destino_with_em_dash_archive(tmp_path)

    result = _run_settings_hook(
        "SessionStart",
        json.dumps({"session_id": "t", "hook_event_name": "SessionStart"}).encode(
            "utf-8"
        ),
        destino,
    )

    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")[:400]
    raw = result.stdout
    assert all(byte < 0x80 for byte in raw), (
        "el hook emitio bytes no-ASCII: con ensure_ascii=False el JSON sale en "
        f"la codepage del pipe; sospechosos={[b for b in raw if b >= 0x80][:5]}"
    )
    text = raw.decode("utf-8")  # estricto: cualquier 0x97 revienta aqui
    ctx = _ctx(json.loads(text))
    assert "em-dash-wot-110a" in ctx, "la leccion con U+2014 no llego al contexto"
    assert RAYA in ctx, (
        "json.loads debe recuperar el caracter ORIGINAL (U+2014), no un "
        "sustituto: el escape \\uXXXX de ensure_ascii=True es reversible"
    )


# WOT-2026-100a + diseno v6 (2026-10-23) -----------------------------------
# WOT-2026-100a hizo que `source` eligiera puerta (`get_bootstrap_context` para
# startup, `get_compact_context` para resume/compact/fork). Medido 2026-10-23:
# ambas puertas pasaban del tope de 10.000 chars de `additionalContext` de
# Claude Code (33.6k y 29.1k), asi que ninguna llegaba entera. Diseno v6: TODAS
# las fuentes usan el MISMO indice acotado (`get_session_index(budget)`), y el
# esquema de salida es el documentado (`hookSpecificOutput`). Fail-open intacto:
# la deteccion de `source` NUNCA puede dejar a una sesion sin memoria.

_ALL_SOURCE_CASES = [
    b"",  # stdin vacio
    b"{}",  # payload sin `source`
    b"not-json",  # payload no-JSON
    b'{"source":"startup"}',
    b'{"source":"clear"}',
    b'{"other":"x"}',  # campo ausente
    b'{"source":"unknown"}',  # valor desconocido
    b'{"source":123}',  # `source` no-string
    b"[1, 2, 3]",  # JSON valido pero no-dict
    b'{"source":"resume"}',
    b'{"source":"compact"}',
    b'{"source":"fork"}',
]


def _quiet_sections(monkeypatch, hook) -> None:
    """Silencia salud/roles para aislar la memoria (sin subprocesos)."""
    monkeypatch.setattr(hook, "_health_line", lambda root: "")
    monkeypatch.setattr(hook, "_role_section", lambda root: "")


def test_session_start_hint_derives_ticket_from_active_work_plan(tmp_path, monkeypatch):
    hook = _hook_module()
    _quiet_sections(monkeypatch, hook)
    monkeypatch.setattr(hook, "_m4_m5_section", lambda root: "")
    collaboration = tmp_path / ".agent" / "collaboration"
    collaboration.mkdir(parents=True)
    (collaboration / "work_plan.md").write_text(
        "# Work plan: WOT-2026-260a\n\nStatus: in_progress\n",
        encoding="utf-8",
    )

    context, failed = hook.assemble_session_context(
        tmp_path, lambda budget: "", max_chars=9_000
    )

    assert failed is False
    assert "--recall --ticket WOT-2026-260a" in context
    assert (
        'al empezar una tarea: python scripts/memory_context.py --recall --query "'
        not in context
    )


@pytest.mark.parametrize("ticket_id", ["WP-2026-111", "WOT-2026-090"])
def test_session_start_hint_accepts_canonical_ticket_without_suffix(
    tmp_path, monkeypatch, ticket_id
):
    hook = _hook_module()
    _quiet_sections(monkeypatch, hook)
    monkeypatch.setattr(hook, "_m4_m5_section", lambda root: "")
    collaboration = tmp_path / ".agent" / "collaboration"
    collaboration.mkdir(parents=True)
    (collaboration / "work_plan.md").write_text(
        f"# Work plan: {ticket_id}\n\nStatus: in_progress\n",
        encoding="utf-8",
    )

    context, failed = hook.assemble_session_context(
        tmp_path, lambda budget: "", max_chars=9_000
    )

    assert failed is False
    assert f"--recall --ticket {ticket_id}" in context
    assert (
        'al empezar una tarea: python scripts/memory_context.py --recall --query "'
        not in context
    )


def test_session_start_hint_keeps_generic_fallback_without_resolvable_ticket(
    tmp_path, monkeypatch
):
    hook = _hook_module()
    cli = "python scripts/memory_context.py"

    hint = hook._expansion_hint(tmp_path, cli)

    assert hint == hook._with_cli(hook._EXPANSION_HINT, cli)


class TestSourceRouting:
    """Toda fuente abre el MISMO indice acotado, con el esquema documentado."""

    @pytest.mark.parametrize("payload", _ALL_SOURCE_CASES)
    def test_every_source_opens_the_bounded_index(
        self, payload, monkeypatch, tmp_path, capsys
    ):
        hook = _hook_module()
        import bus.memory_loader as ml

        budgets: list[int] = []
        monkeypatch.setattr(
            ml,
            "get_session_index",
            lambda budget=0: (budgets.append(budget), "SESSION-IDX")[1],
        )
        _quiet_sections(monkeypatch, hook)
        _set_stdin_bytes(monkeypatch, payload)
        monkeypatch.chdir(tmp_path)

        assert hook.main() == 0
        out = json.loads(capsys.readouterr().out)

        assert len(budgets) == 1, f"{payload!r}: una sola lectura de memoria"
        assert 0 < budgets[0] <= ml.INDEX_BUDGET_CHARS
        assert "SESSION-IDX" in _ctx(out)
        assert set(out.keys()) == {"hookSpecificOutput"}, (
            "sin fallo, el esquema es EXACTAMENTE hookSpecificOutput (sin "
            "systemMessage ni additionalContext en la raiz)"
        )
        assert out["hookSpecificOutput"]["hookEventName"] == "SessionStart"

    def test_root_level_additional_context_is_never_emitted(
        self, monkeypatch, tmp_path, capsys
    ):
        """P0 (diseno v6): la forma vieja `{"additionalContext": ...}` en la raiz
        la DESCARTA Claude Code -- 577 ejecuciones del hook sin un solo
        `hook_additional_context`. Caso negativo del contrato del esquema.

        MUTACION ALCANZABLE: volver a `json.dumps({"additionalContext": ctx})`
        -> este test cae.
        """
        hook = _hook_module()
        import bus.memory_loader as ml

        monkeypatch.setattr(ml, "get_session_index", lambda budget=0: "IDX")
        _quiet_sections(monkeypatch, hook)
        _set_stdin_bytes(monkeypatch, b'{"source":"startup"}')
        monkeypatch.chdir(tmp_path)

        assert hook.main() == 0
        out = json.loads(capsys.readouterr().out)
        assert "additionalContext" not in out
        assert isinstance(out["hookSpecificOutput"]["additionalContext"], str)

    def test_loader_failure_is_reported_and_distinct_from_empty(
        self, monkeypatch, tmp_path, capsys
    ):
        """Ronda 4 #59: fallo de carga != corpus vacio. El fallo lleva el
        imperativo agnostico y un `systemMessage`; el vacio no alarma.

        MUTACION ALCANZABLE: devolver "" en vez de None desde `_load_context`
        ante una excepcion -> el fallo se confunde con vacio y el test cae.
        """
        hook = _hook_module()
        import bus.memory_loader as ml

        def _boom(budget=0):
            raise RuntimeError("loader roto")

        monkeypatch.setattr(ml, "get_session_index", _boom)
        _quiet_sections(monkeypatch, hook)
        _set_stdin_bytes(monkeypatch, b'{"source":"resume"}')
        monkeypatch.chdir(tmp_path)
        assert hook.main() == 0
        failed = json.loads(capsys.readouterr().out)
        assert "NO se pudo cargar" in _ctx(failed)
        assert "memory_context.py --bootstrap" in _ctx(failed)
        assert "--bootstrap" in failed.get("systemMessage", "")

        monkeypatch.setattr(ml, "get_session_index", lambda budget=0: "")
        _set_stdin_bytes(monkeypatch, b'{"source":"startup"}')
        assert hook.main() == 0
        empty = json.loads(capsys.readouterr().out)
        assert "corpus esta vacio" in _ctx(empty)
        assert "NO se pudo cargar" not in _ctx(empty)
        assert "systemMessage" not in empty

    def test_total_payload_respects_the_session_cap(
        self, monkeypatch, tmp_path, capsys
    ):
        """El payload final nunca pasa `SESSION_CONTEXT_MAX_CHARS`, aunque las
        secciones fijas y el indice vengan sobredimensionados (recorte duro, sin
        excepcion).

        MUTACION ALCANZABLE: quitar el recorte final de
        `assemble_session_context` -> este test cae.
        """
        hook = _hook_module()
        import bus.memory_loader as ml

        monkeypatch.setattr(ml, "get_session_index", lambda budget=0: "X" * 50_000)
        monkeypatch.setattr(hook, "_health_line", lambda root: "H" * 5_000)
        monkeypatch.setattr(hook, "_role_section", lambda root: "R" * 5_000)
        _set_stdin_bytes(monkeypatch, b'{"source":"startup"}')
        monkeypatch.chdir(tmp_path)

        assert hook.main() == 0
        ctx = _ctx(json.loads(capsys.readouterr().out))
        assert len(ctx) <= ml.SESSION_CONTEXT_MAX_CHARS
        assert "Memoria: cuando expandir" in ctx, "la pista va primero y sobrevive"

    def test_fail_open_when_the_payload_cannot_be_parsed(
        self, monkeypatch, tmp_path, capsys
    ):
        """`json.loads` lanza al parsear `source`: `main()` sigue entregando el
        indice, sin propagar y con exit 0.

        MUTACION ALCANZABLE: dejar que `json.loads` propague desde
        `_read_source` -> la excepcion sale de `main()` y el test cae.
        """
        hook = _hook_module()
        import bus.memory_loader as ml

        monkeypatch.setattr(ml, "get_session_index", lambda budget=0: "SESSION-IDX")
        _quiet_sections(monkeypatch, hook)
        _set_stdin_bytes(monkeypatch, b'{"source":"resume"}')

        class _FakeJson:
            dumps = staticmethod(json.dumps)

            @staticmethod
            def loads(*_args, **_kwargs):
                raise ValueError("payload no parseable")

        monkeypatch.setattr(hook, "json", _FakeJson)
        monkeypatch.chdir(tmp_path)

        assert hook.main() == 0
        out = json.loads(capsys.readouterr().out)
        assert "SESSION-IDX" in _ctx(out)


# --------------------------------------------------------------------------- #
# WOT-2026-127e R4-1: hook muestra "motor:" como clave cuando se corre en un
# motor sin destino pareado (H-1, BLOCKER).
# --------------------------------------------------------------------------- #


def test_hook_health_line_labels_motor_when_no_paired_destination(tmp_path) -> None:
    """R4-1: el hook etiquete "motor:" en Salud de la memoria al correr en un motor
    sin destino pareado (H-1, BLOCKER).

    Fija que la linea de salud empieza por `Salud de la memoria: motor:` y no
    contiene `destino:` cuando el cwd es un motor (con bus/memory_loader.py y
    .claude/) sin motor_destination_link.json. Mutation-verify: quitar la rama
    `_is_motor(project_root)` en main() -> la clave vuelve a ser "destino"
    (test ROJO).
    """
    motor = tmp_path / "motor_h1"
    motor.mkdir()
    (motor / ".claude").mkdir()
    (motor / "bus").mkdir()
    (motor / "bus" / "memory_loader.py").write_text("# x", encoding="utf-8")
    mem = motor / ".agent" / "runtime" / "memory"
    mem.mkdir(parents=True)
    (mem / "observations.jsonl").write_text(
        json.dumps(
            {
                "id": "obs-x",
                "topic": "t",
                "signal": "s",
                "source": "test",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    result = _run_without_git(motor)

    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")[:400]
    ctx = _ctx(json.loads(result.stdout.decode("utf-8", "replace")))
    line = next(ln for ln in ctx.splitlines() if ln.startswith("Salud de la memoria:"))
    assert line.startswith("Salud de la memoria: motor:"), (
        f"Con motor sin destino pareado, la linea debe empezar con 'Salud de la memoria: motor:', "
        f"empieza con: {line[:60]}"
    )
    assert "destino:" not in line, (
        f"Con motor sin destino pareado, no debe contener 'destino:', linea: {line}"
    )


# --------------------------------------------------------------------------- #
# WOT-2026-161g (F1/3, TR-26): el arranque de sesion arma el centinela de
# espera en `observe` si NO habia ninguno. Consume la superficie CERRADA de
# 160z (ruta unica, caducidad EN LECTURA) y nunca la edita.
# --------------------------------------------------------------------------- #

_SENTINEL_LITERAL = "espera_checklist_mode.json"


def _neighbour_hook():
    """Carga `native_stop_hook` (160z) para contrastar la ruta compartida."""
    spec = importlib.util.spec_from_file_location(
        "ns_hook_161g", _ROOT / ".agent" / "hooks" / "native_stop_hook.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _project_root(tmp_path: Path, name: str = "proyecto") -> Path:
    """Raiz REALISTA de proyecto:

    `.claude/` + `.agent/runtime/`, como un motor o un destino real. Un tmp de
    pytest SIN `.claude` resuelve a `C:\\Users\\<user>` (que si lo tiene), asi
    que los tests de armado deben crear la raiz de proyecto ellos mismos.
    """
    root = tmp_path / name
    (root / ".claude").mkdir(parents=True)
    (root / ".agent" / "runtime").mkdir(parents=True)
    return root


def _sentinel(root: Path) -> Path:
    """Ruta del centinela tomada de 160z, NO del helper bajo prueba (a-04)."""
    return root / _neighbour_hook().ESPERA_SENTINEL_RELPATH


def _prepare_main(monkeypatch, hook) -> None:
    """Fija la camara de memoria y silencia salud/roles para aislar el payload."""
    import bus.memory_loader as ml

    monkeypatch.setattr(ml, "get_session_index", lambda budget=0: "SESSION-IDX")
    _quiet_sections(monkeypatch, hook)
    _set_stdin_bytes(monkeypatch, b'{"source":"startup"}')


def _session_motor_fixture(
    tmp_path: Path,
    *,
    linked: bool = False,
    hook_text: str | None = None,
) -> tuple[Path, Path]:
    """Create a temporary motor checkout and optionally a linked worktree."""
    primary = tmp_path / "motor-primary"
    primary.mkdir()
    (primary / ".claude").mkdir()
    (primary / ".agent" / "runtime").mkdir(parents=True)
    (primary / "scripts").mkdir()
    (primary / "scripts" / "check_guard_denominator_policy.py").write_text(
        "# motor marker\n", encoding="utf-8"
    )
    subprocess.run(["git", "init", "-q"], cwd=primary, check=True)
    subprocess.run(["git", "config", "user.name", "test"], cwd=primary, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.invalid"],
        cwd=primary,
        check=True,
    )
    subprocess.run(["git", "add", "."], cwd=primary, check=True)
    subprocess.run(["git", "commit", "-qm", "fixture"], cwd=primary, check=True)

    hook_path = primary / ".git" / "hooks" / "pre-commit"
    if hook_text is not None:
        hook_path.write_text(hook_text, encoding="utf-8")

    if not linked:
        return primary, primary

    linked_root = tmp_path / "motor-linked"
    subprocess.run(
        ["git", "worktree", "add", "-q", "-b", "linked", str(linked_root)],
        cwd=primary,
        check=True,
    )
    return linked_root, linked_root


def _run_motor_warning(monkeypatch, capsys, hook, root: Path, motor: Path) -> str:
    """Run the real hook entry point with a temporary motor resolver."""
    _prepare_main(monkeypatch, hook)
    monkeypatch.setattr(hook, "_motor_root", lambda _root: motor)
    monkeypatch.chdir(root)
    assert hook.main() == 0
    return _ctx(json.loads(capsys.readouterr().out))


def test_session_start_warns_when_motor_hook_lacks_bare_containment(
    monkeypatch, tmp_path, capsys
) -> None:
    """c-05: a motor pre-commit without the marker emits a visible warning."""
    root, motor = _session_motor_fixture(tmp_path, hook_text="# no marker\n")
    ctx = _run_motor_warning(monkeypatch, capsys, _hook_module(), root, motor)
    assert "[WARN] falta contencion core.bare" in ctx


def test_session_start_warns_from_linked_worktree_when_motor_hook_lacks_marker(
    monkeypatch, tmp_path, capsys
) -> None:
    """c-05: linked worktree resolution finds the shared hook and warns."""
    root, motor = _session_motor_fixture(
        tmp_path, linked=True, hook_text="# no marker\n"
    )
    ctx = _run_motor_warning(monkeypatch, capsys, _hook_module(), root, motor)
    assert "[WARN] falta contencion core.bare" in ctx


def test_session_start_is_silent_when_motor_hook_has_bare_containment(
    monkeypatch, tmp_path, capsys
) -> None:
    """c-05: the exact containment marker suppresses the warning."""
    root, motor = _session_motor_fixture(tmp_path, hook_text="# contencion core.bare\n")
    ctx = _run_motor_warning(monkeypatch, capsys, _hook_module(), root, motor)
    assert "[WARN] falta contencion core.bare" not in ctx


def test_session_start_is_silent_when_motor_has_no_common_hook(
    monkeypatch, tmp_path, capsys
) -> None:
    """c-05: an absent common hook is fail-open and silent."""
    root, motor = _session_motor_fixture(tmp_path)
    ctx = _run_motor_warning(monkeypatch, capsys, _hook_module(), root, motor)
    assert "[WARN] falta contencion core.bare" not in ctx


def test_session_start_is_silent_for_a_repo_that_is_not_the_motor(
    monkeypatch, tmp_path, capsys
) -> None:
    """c-05: a project root without the motor marker is not inspected."""
    root = _project_root(tmp_path, "not-a-motor")
    ctx = _run_motor_warning(monkeypatch, capsys, _hook_module(), root, root)
    assert "[WARN] falta contencion core.bare" not in ctx


@pytest.fixture(autouse=True)
def _centinela_real_intacto():
    """C4/161g: ningun test deja armado el centinela REAL del repo.

    `test_hook_emits_memory_context` corre el hook con `cwd=_ROOT`, y el armado
    de 161g escribe bajo `.agent/runtime/` del repo (medido: lo hizo en la 1a
    corrida). Este guard guarda el estado previo (hoy: ausente) y lo restaura
    al terminar, para que la focal no deje rastro ni cambie el centinela real.
    """
    sentinel = _ROOT / _neighbour_hook().ESPERA_SENTINEL_RELPATH
    previo = sentinel.read_bytes() if sentinel.is_file() else None
    mtime = sentinel.stat().st_mtime_ns if previo is not None else None
    try:
        yield
    finally:
        if previo is None:
            if sentinel.exists():
                sentinel.unlink()
        else:
            sentinel.write_bytes(previo)
            if mtime is not None:
                os.utime(sentinel, ns=(mtime, mtime))


def test_arranque_arma_observe_si_no_habia_centinela(
    monkeypatch, tmp_path, capsys
) -> None:
    """a-01: main() sobre una raiz de proyecto SIN centinela crea `observe`.

    Afirma el CONTENIDO (mode y activated_at UTC parseable), no solo que el
    fichero exista: un test de existencia seria un floor.
    MUTACION M1: quitar `_arm_espera_observe(root)` de main() -> no hay fichero
    y este test cae (mata a-07).
    """
    root = _project_root(tmp_path)
    hook = _hook_module()
    _prepare_main(monkeypatch, hook)
    monkeypatch.chdir(root)

    assert hook.main() == 0
    captured = capsys.readouterr()

    sentinel = _sentinel(root)
    assert sentinel.is_file(), "el arranque no armo el centinela (a-01)"
    data = json.loads(sentinel.read_text(encoding="utf-8"))
    assert data["mode"] == "observe"
    activated = datetime.fromisoformat(data["activated_at"])
    assert activated.tzinfo is not None
    assert activated.utcoffset().total_seconds() == 0, "activated_at debe ser UTC"
    assert captured.err == "", f"el arranque escribio en stderr: {captured.err!r}"
    assert "hookSpecificOutput" in json.loads(captured.out)


def test_arma_es_idempotente_y_no_refresca_activated_at(
    monkeypatch, tmp_path, capsys
) -> None:
    """a-02: dos arranques sobre la misma raiz conservan bytes y `activated_at`.

    CONTROL POSITIVO: una raiz NUEVA obtiene su propio activated_at.
    MUTACION M2: abrir con "w" en vez de "x" (sobrescribir siempre) -> el
    primer activated_at se pierde y mtime cambia.
    MUTACION M3: invertir la guarda de proyecto (no armar nunca) -> el control
    positivo se queda sin fichero.
    """
    root = _project_root(tmp_path, "repetido")
    hook = _hook_module()
    _prepare_main(monkeypatch, hook)
    monkeypatch.chdir(root)

    assert hook.main() == 0
    capsys.readouterr()
    sentinel = _sentinel(root)
    first_bytes = sentinel.read_bytes()
    first_mtime = sentinel.stat().st_mtime_ns

    assert hook.main() == 0
    capsys.readouterr()
    assert sentinel.read_bytes() == first_bytes, (
        "el 2o arranque reescribio el centinela"
    )
    assert sentinel.stat().st_mtime_ns == first_mtime

    otra = _project_root(tmp_path, "nueva")
    monkeypatch.chdir(otra)
    assert hook.main() == 0
    capsys.readouterr()
    nueva = json.loads(_sentinel(otra).read_text(encoding="utf-8"))
    assert nueva["mode"] == "observe"
    assert nueva["activated_at"] != json.loads(first_bytes)["activated_at"]


def test_no_toca_observe_caducado_ni_block_ni_ilegible(
    monkeypatch, tmp_path, capsys
) -> None:
    """161g (decision del PASO 0): si el fichero EXISTE no se escribe nunca.

    Casos: `observe` caducado (25 h), `block` vigente y fichero no-dict. Los
    tres conservan BYTES y mtime; la caducidad la decide 160z en lectura
    (`sentinel_expiry`), de modo que el TTL de 24 h no se resetea.
    MUTACION M8: re-armar el caducado -> el sha del fichero cambia.
    """
    when = datetime.now(timezone.utc)
    casos = {
        "caducado": {
            "mode": "observe",
            "activated_at": (when - timedelta(hours=25)).isoformat(),
        },
        "block": {"mode": "block", "activated_at": when.isoformat()},
        "no_dict": [1, 2, 3],
    }
    hook = _hook_module()
    _prepare_main(monkeypatch, hook)

    for nombre, contenido in casos.items():
        root = _project_root(tmp_path, nombre)
        sentinel = _sentinel(root)
        sentinel.write_text(json.dumps(contenido), encoding="utf-8")
        antes = sentinel.read_bytes()
        antes_mtime = sentinel.stat().st_mtime_ns

        monkeypatch.chdir(root)
        assert hook.main() == 0
        capsys.readouterr()

        assert sentinel.read_bytes() == antes, f"{nombre}: el arranque lo reescribio"
        assert sentinel.stat().st_mtime_ns == antes_mtime, f"{nombre}: mtime cambio"


def test_no_arma_en_cwd_arbitrario_sin_claude(monkeypatch, tmp_path, capsys) -> None:
    """C2: el helper jamas crea `.agent/runtime` fuera de un proyecto real.

    Caso DIRECTO (el que mata el mutante): raiz con `.claude/` pero SIN
    `.agent/` -- el HOME de esta maquina, o cualquier ancestro con `.claude/`.
    El helper debe salir sin crear NADA.
    Nota medida: con el `tmp_path` de este repo (re-anclado dentro del arbol,
    `tests/sandbox/test_runtime/session_<pid>/...`) un cwd sin `.claude` resuelve
    a la raiz del REPO, no al HOME, asi que el caso del HOME solo se puede
    ejercitar llamando al helper con la raiz ya resuelta.
    MUTACION: quitar la guarda `.agent/` -> se crea `.agent/runtime` en la raiz
    con solo `.claude` (rojo) y ademas se arma el centinela REAL del repo.
    """
    hook = _hook_module()
    solo_claude = tmp_path / "solo_claude"
    (solo_claude / ".claude").mkdir(parents=True)

    hook._arm_espera_observe(solo_claude)

    assert not (solo_claude / ".agent").exists(), (
        "el helper creo .agent/ en una raiz sin .agent/ (C2)"
    )
    assert list(solo_claude.rglob("*.json")) == []
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == ""

    # Integracion: un cwd arbitrario no recibe `.agent/runtime` por su cuenta.
    home_agent = Path.home() / ".agent"
    home_antes = home_agent.exists()
    vacio = tmp_path / "vacio"
    vacio.mkdir()
    _prepare_main(monkeypatch, hook)
    monkeypatch.chdir(vacio)
    assert hook.main() == 0
    capsys.readouterr()
    assert list(vacio.rglob("*.json")) == []
    assert home_agent.exists() == home_antes, "el arranque escribio en el HOME"


def test_armado_usa_apertura_exclusiva_y_traga_fileexistserror(
    monkeypatch, tmp_path, capsys
) -> None:
    """C1: apertura EXCLUSIVA (`open(..., "x")`) y FileExistsError = "ya existia".

    El armado no hace comprobar-y-escribir: la atomicidad la da el propio
    `open(..., "x")`, asi que dos arranques simultaneos no se pisan.
    MUTACION (C1): abrir con "w" -> el modo registrado deja de ser "x" y el
    segundo llegada sobrescribe (rojo en este test y en a-02).
    """
    root = _project_root(tmp_path)
    hook = _hook_module()
    real_open = open
    modos: list[str] = []

    def _record(path, mode="r", *args, **kwargs):
        modos.append(mode)
        return real_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(hook, "open", _record, raising=False)
    hook._arm_espera_observe(root)

    assert modos == ["x"], f"el armado no abrio en modo exclusivo: {modos}"
    assert _sentinel(root).is_file()
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == "", "el armado no debe hablar"

    carrera = _project_root(tmp_path, "carrera")
    sentinel = _sentinel(carrera)
    sentinel.write_text(
        json.dumps(
            {"mode": "block", "activated_at": datetime.now(timezone.utc).isoformat()}
        ),
        encoding="utf-8",
    )
    antes = sentinel.read_bytes()
    hook._arm_espera_observe(carrera)  # open("x") -> FileExistsError -> se traga
    assert sentinel.read_bytes() == antes
    assert json.loads(antes)["mode"] == "block"


def test_armado_es_fail_open_ante_oserror(monkeypatch, tmp_path, capsys) -> None:
    """a-03: si la escritura lanza OSError, main() sale 0 y el payload no cambia.

    Se parchea el `open` que el codigo USA de verdad -- el builtin resuelto por
    el global del hook -- no `Path.write_text` (leccion mock-drift).
    MUTACION M4: quitar el try/except (o re-lanzar) -> la excepcion sale de
    main() y el test cae.
    """
    root = _project_root(tmp_path)
    hook = _hook_module()
    _prepare_main(monkeypatch, hook)

    def _boom(*_args, **_kwargs):
        raise OSError(28, "disco lleno (simulado)")

    monkeypatch.setattr(hook, "open", _boom, raising=False)
    monkeypatch.chdir(root)
    assert hook.main() == 0
    fallo = capsys.readouterr()
    assert not _sentinel(root).exists()
    assert "SESSION-IDX" in _ctx(json.loads(fallo.out))
    assert fallo.err == ""

    # Misma raiz: el fallo de escritura no puede alterar el payload frente a
    # una corrida en la que el centinela YA existe (no se intenta escribir).
    _sentinel(root).write_text(
        json.dumps(
            {"mode": "block", "activated_at": datetime.now(timezone.utc).isoformat()}
        ),
        encoding="utf-8",
    )
    assert hook.main() == 0
    base = capsys.readouterr()
    assert json.loads(fallo.out) == json.loads(base.out), "el OSError altero el payload"


def test_armado_es_fail_open_si_el_gancho_vecino_no_carga(
    monkeypatch, tmp_path, capsys
) -> None:
    """C5: un fallo al importar el vecino no rompe el arranque ni el payload.

    MUTACION M4 (variante import): sacar `_espera_sentinel_relpath()` del
    try/except -> FileNotFoundError sale de main() y el test cae.
    """
    root = _project_root(tmp_path)
    hook = _hook_module()
    _prepare_main(monkeypatch, hook)
    monkeypatch.setattr(hook, "_NEIGHBOUR_HOOK_FILENAME", "no_existe_161g.py")
    monkeypatch.chdir(root)

    assert hook.main() == 0
    captured = capsys.readouterr()
    assert not _sentinel(root).exists()
    assert "SESSION-IDX" in _ctx(json.loads(captured.out))
    assert captured.err == ""


def test_payload_identico_con_y_sin_armado(monkeypatch, tmp_path, capsys) -> None:
    """a-05/C3: el armado no cambia el payload (claves Y valores) ni emite nada.

    Misma raiz en las DOS corridas (el payload incluye rutas y fragmentos
    dependientes del root): la 1a arma, la 2a encuentra el centinela y no
    escribe. Si el armado tocara el payload, las dos salidas diferirian.
    MUTACION M7: meter el estado del centinela en el contexto -> los payloads
    difieren y el test cae.
    """
    root = _project_root(tmp_path, "misma_raiz")
    hook = _hook_module()
    _prepare_main(monkeypatch, hook)
    monkeypatch.chdir(root)

    assert hook.main() == 0
    con_armado = capsys.readouterr()
    sentinel = _sentinel(root)
    assert sentinel.is_file(), "la 1a corrida debia armar"
    bytes_armado = sentinel.read_bytes()

    assert hook.main() == 0
    sin_armado = capsys.readouterr()
    assert sentinel.read_bytes() == bytes_armado

    assert json.loads(con_armado.out) == json.loads(sin_armado.out), (
        "el armado altero claves o valores del payload de contexto (a-05)"
    )
    assert con_armado.err == "" and sin_armado.err == ""


def test_armado_va_antes_de_imprimir_el_payload(monkeypatch, tmp_path, capsys) -> None:
    """C5: la llamada va DESPUES de ensamblar y ANTES de `_print_context_safely`.

    Mide el orden observable: cuando se imprime, el centinela ya existe.
    MUTACION: mover `_arm_espera_observe(root)` por debajo del print -> rojo.
    """
    root = _project_root(tmp_path)
    hook = _hook_module()
    _prepare_main(monkeypatch, hook)
    vistos: list[bool] = []
    real_print = hook._print_context_safely

    def _spy(context, system_message=None):
        vistos.append(_sentinel(root).is_file())
        return real_print(context, system_message)

    monkeypatch.setattr(hook, "_print_context_safely", _spy)
    monkeypatch.chdir(root)

    assert hook.main() == 0
    capsys.readouterr()
    assert vistos == [True], "el payload se imprimio antes de armar el centinela"


def test_ruta_del_centinela_una_sola_fuente_en_el_arranque() -> None:
    """a-04: el arranque IMPORTA la ruta de 160z; 0 literales duplicados.

    CONTROL POSITIVO: el censo SI ve el literal cuando existe (el gancho vecino
    lo tiene una vez), asi que no es un censo que siempre devuelve 0 ante un
    literal inyectado.
    MUTACION M5: duplicar el literal de la ruta en session_start_hook.py -> rojo.
    """
    hook = _hook_module()
    neighbour = _neighbour_hook()
    assert hook._espera_sentinel_relpath() == neighbour.ESPERA_SENTINEL_RELPATH

    source = _HOOK.read_text(encoding="utf-8")
    assert source.count(_SENTINEL_LITERAL) == 0, (
        "session_start_hook.py duplica el literal de la ruta (a-04)"
    )
    neighbour_source = Path(neighbour.__file__).read_text(encoding="utf-8")
    assert neighbour_source.count(_SENTINEL_LITERAL) == 1, (
        "control positivo: el censo debe ver el literal donde existe"
    )


def test_session_start_warns_on_expired_sentinel(monkeypatch, tmp_path, capsys) -> None:
    """Before: hay un observe caducado; During: arranca y lee sin escribir.

    After: ambos canales avisan y el control fresco permanece silencioso.
    MUTACION: rearmar o silenciar la caducidad deja el test en rojo.
    """
    old = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
    root = _project_root(tmp_path, "caducado")
    sentinel = _sentinel(root)
    sentinel.write_text(json.dumps({"mode": "observe", "activated_at": old}))
    before = sentinel.read_bytes()
    hook = _hook_module()
    _prepare_main(monkeypatch, hook)
    monkeypatch.chdir(root)

    assert hook.main() == 0
    out = json.loads(capsys.readouterr().out)
    ctx = _ctx(out)
    assert "CENTINELA-ESPERA-EXPIRADO" in ctx
    assert "CENTINELA-ESPERA-EXPIRADO" in out["systemMessage"]
    assert sentinel.read_bytes() == before

    fresh_root = _project_root(tmp_path, "fresco")
    fresh = _sentinel(fresh_root)
    fresh.write_text(
        json.dumps(
            {"mode": "observe", "activated_at": datetime.now(timezone.utc).isoformat()}
        )
    )
    fresh_before = fresh.read_bytes()
    _prepare_main(monkeypatch, hook)
    monkeypatch.chdir(fresh_root)
    assert hook.main() == 0
    fresh_out = json.loads(capsys.readouterr().out)
    assert "CENTINELA-ESPERA-" not in _ctx(fresh_out)
    assert "CENTINELA-ESPERA-" not in fresh_out.get("systemMessage", "")
    assert fresh.read_bytes() == fresh_before


def test_session_start_warns_on_unreadable_sentinel(
    monkeypatch, tmp_path, capsys
) -> None:
    """Before: cada centinela no es legible; During: se valida en bytes.

    After: ambos canales contienen ILEGIBLE y no se propaga ninguna excepcion.
    MUTACION: aceptar no-dict o fecha ausente como fresco deja un caso verde.
    """
    casos = [b"\xff\xfe\x00", b"{roto", b"[1,2,3]", b'{"mode":"observe"}']
    hook = _hook_module()
    for index, raw in enumerate(casos):
        root = _project_root(tmp_path, f"ilegible_{index}")
        sentinel = _sentinel(root)
        sentinel.write_bytes(raw)
        _prepare_main(monkeypatch, hook)
        monkeypatch.chdir(root)
        assert hook.main() == 0
        out = json.loads(capsys.readouterr().out)
        assert "CENTINELA-ESPERA-ILEGIBLE" in _ctx(out)
        assert "CENTINELA-ESPERA-ILEGIBLE" in out["systemMessage"]


def test_session_start_silent_when_sentinel_absent_or_off_or_empty(
    monkeypatch, tmp_path, capsys
) -> None:
    """Before: hay estados silenciosos y un control roto; During: se arranca.

    After: solo el control roto avisa; ausente, vacio, {} y off no lo hacen.
    MUTACION: evaluar off despues de caducidad o tratar vacio como ilegible cae.
    """
    old = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()
    casos = [
        None,
        b"",
        b"{}",
        b'{"mode":"off"}',
        json.dumps({"mode": "off", "activated_at": old}).encode(),
    ]
    hook = _hook_module()
    for index, raw in enumerate(casos):
        root = _project_root(tmp_path, f"silencio_{index}")
        if raw is not None:
            _sentinel(root).write_bytes(raw)
        _prepare_main(monkeypatch, hook)
        monkeypatch.chdir(root)
        assert hook.main() == 0
        out = json.loads(capsys.readouterr().out)
        assert "CENTINELA-ESPERA-" not in _ctx(out)
        assert "CENTINELA-ESPERA-" not in out.get("systemMessage", "")

    root = _project_root(tmp_path, "control_roto")
    _sentinel(root).write_bytes(b"{roto")
    _prepare_main(monkeypatch, hook)
    monkeypatch.chdir(root)
    assert hook.main() == 0
    out = json.loads(capsys.readouterr().out)
    assert "CENTINELA-ESPERA-ILEGIBLE" in _ctx(out)
    assert "CENTINELA-ESPERA-ILEGIBLE" in out["systemMessage"]


def test_session_start_expired_warning_respects_the_session_cap(
    monkeypatch, tmp_path, capsys
) -> None:
    """Before: el contexto ensamblado llena el tope y el centinela caduca.

    During: se anade el aviso entero, recortando solo la cola del contexto.
    After: el payload cabe en 9000, conserva la pista inicial y el aviso.
    MUTACION: quitar el recorte del helper hace que len(ctx) supere 9000.
    """
    old = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
    root = _project_root(tmp_path, "tope")
    _sentinel(root).write_text(
        json.dumps({"mode": "observe", "activated_at": old}), encoding="utf-8"
    )
    hook = _hook_module()
    import bus.memory_loader as ml

    monkeypatch.setattr(ml, "get_session_index", lambda budget=0: "X" * 50_000)
    _quiet_sections(monkeypatch, hook)
    _set_stdin_bytes(monkeypatch, b'{"source":"startup"}')
    monkeypatch.chdir(root)

    assert hook.main() == 0
    out = json.loads(capsys.readouterr().out)
    ctx = _ctx(out)
    assert len(ctx) <= ml.SESSION_CONTEXT_MAX_CHARS
    assert "CENTINELA-ESPERA-EXPIRADO" in ctx
    assert ctx.startswith("**Memoria: cuando expandir")


def test_session_start_failed_memory_and_expired_warning_share_system_message(
    monkeypatch, tmp_path, capsys
) -> None:
    """Before: falla la memoria y el centinela esta caducado.

    During: main construye el systemMessage combinado de fallo y aviso.
    After: ambos textos aparecen en el mismo mensaje para el usuario.
    MUTACION: quitar el aviso de la rama failed del systemMessage hace caer
    esta prueba.
    """
    old = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
    root = _project_root(tmp_path, "fallo_y_aviso")
    _sentinel(root).write_text(
        json.dumps({"mode": "observe", "activated_at": old}), encoding="utf-8"
    )
    hook = _hook_module()
    import bus.memory_loader as ml

    def _boom(budget=0):
        raise RuntimeError("loader roto")

    monkeypatch.setattr(ml, "get_session_index", _boom)
    _quiet_sections(monkeypatch, hook)
    _set_stdin_bytes(monkeypatch, b'{"source":"startup"}')
    monkeypatch.chdir(root)

    assert hook.main() == 0
    system_message = json.loads(capsys.readouterr().out)["systemMessage"]
    assert "memory_context.py --bootstrap" in system_message
    assert "CENTINELA-ESPERA-EXPIRADO" in system_message


def test_session_start_expired_warning_states_the_remedy(
    monkeypatch, tmp_path, capsys
) -> None:
    """Before: existe un centinela observe caducado.

    During: el hook emite el aviso de espera con su comando de reparacion.
    After: el contexto contiene el remedio operativo.
    MUTACION: quitar el remedio del texto del aviso hace caer esta prueba.
    """
    old = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
    root = _project_root(tmp_path, "remedio")
    _sentinel(root).write_text(
        json.dumps({"mode": "observe", "activated_at": old}), encoding="utf-8"
    )
    hook = _hook_module()
    _prepare_main(monkeypatch, hook)
    monkeypatch.chdir(root)

    assert hook.main() == 0
    ctx = _ctx(json.loads(capsys.readouterr().out))
    assert "espera_checklist_mode.py on" in ctx


def test_arranque_no_rearma_ni_reescribe_off_manual(monkeypatch, tmp_path, capsys):
    """Before: hay un off manual y otro creado por la via real del ticket.

    During: el arranque intenta armar observe sin tocar ninguno de los dos.
    After: bytes y mtime permanecen identicos en ambos casos.
    MUTANTE: borra el fichero si mode==off en _arm_espera_observe; open('x')
    -> open('w') tambien debe caer.
    """
    root = _project_root(tmp_path, "manual")
    sentinel = _sentinel(root)
    sentinel.write_bytes(b'{"mode":"off"}')
    antes_bytes = sentinel.read_bytes()
    antes_mtime = sentinel.stat().st_mtime_ns
    hook = _hook_module()
    _prepare_main(monkeypatch, hook)
    monkeypatch.chdir(root)

    assert hook.main() == 0
    capsys.readouterr()
    assert sentinel.read_bytes() == antes_bytes
    assert sentinel.stat().st_mtime_ns == antes_mtime

    control_root = _project_root(tmp_path, "control")
    from scripts import espera_checklist_mode as mode

    assert (
        mode.main(
            [
                "off",
                "--reason",
                "control p-56d",
                "--root",
                str(control_root),
            ]
        )
        == 0
    )
    capsys.readouterr()
    control_sentinel = _sentinel(control_root)
    assert json.loads(control_sentinel.read_text(encoding="utf-8"))["mode"] == "off"
    control_bytes = control_sentinel.read_bytes()
    control_mtime = control_sentinel.stat().st_mtime_ns
    monkeypatch.chdir(control_root)

    assert hook.main() == 0
    capsys.readouterr()
    assert control_sentinel.read_bytes() == control_bytes
    assert control_sentinel.stat().st_mtime_ns == control_mtime
