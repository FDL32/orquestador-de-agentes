"""Pruebas de los seis invariantes de WOT-2026-369a.

Before: el hook de SessionStart puede cargar sus dependencias de vuelo.
During: cada prueba ejerce una medicion positiva y sus mutaciones relevantes.
After: el arranque expone mediciones explicitas, el peor rc y artefactos reproducibles.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID


ROOT = Path(__file__).resolve().parents[2]
HOOK_PATH = ROOT / ".agent" / "hooks" / "session_start_hook.py"
HOOK_SPEC = importlib.util.spec_from_file_location(
    "session_start_hook_arranque", HOOK_PATH
)
if HOOK_SPEC is None or HOOK_SPEC.loader is None:
    raise RuntimeError("no se pudo cargar session_start_hook.py")
HOOK = importlib.util.module_from_spec(HOOK_SPEC)
HOOK_SPEC.loader.exec_module(HOOK)


CTX_ID = "ctx-identity"
TRANSCRIPT_NAME = "native-thread.jsonl"
ORDER_IDS = (
    "8a1b1645-8486-407d-a7c1-cf024072de39",
    "bf8ee3f2-6f6e-40e4-a9a4-fa4c5437b436",
)
_USE_TRANSCRIPT = object()


def _write_fixture(flight: Path, mode: str = "observe") -> Path:
    """Before: ``flight`` es un directorio temporal vacio.

    During: crea el estado de modo, el registro de ordenes y un transcript sin
        la frase literal antigua.
    After: devuelve la ruta del transcript que resolvera la identidad.
    """
    (flight / "diseno").mkdir(parents=True, exist_ok=True)
    (flight / "stop_consult_mode.json").write_text(
        json.dumps({"mode": mode}) + "\n", encoding="utf-8"
    )
    operation = """# OPERACION_EN_CURSO_CO-281

## 8. Ordenes verificadas

- messageId: 8a1b1645-8486-407d-a7c1-cf024072de39 - conservar la secuencia del vuelo.

## 9. Ordenes verificadas adicionales

- messageId: bf8ee3f2-6f6e-40e4-a9a4-fa4c5437b436 - medir antes de decidir.
"""
    (flight / "diseno" / "OPERACION_EN_CURSO_CO-281.md").write_text(
        operation, encoding="utf-8"
    )
    transcript = flight / TRANSCRIPT_NAME
    transcript.write_text(
        json.dumps(
            {
                "type": "user",
                "message": {"role": "user", "content": "activar la coordinadora"},
            }
        )
        + "\n"
        + json.dumps(
            {
                "type": "assistant",
                "message": {"usage": {"input_tokens": 12}},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    return transcript


def _module(**functions):
    """Before: ``functions`` son operaciones fake de un sibling.

    During: las empaqueta como modulo minimo cargable por el hook.
    After: devuelve un namespace que permite verificar los argumentos reales.
    """
    return SimpleNamespace(**functions)


def _install_siblings(
    monkeypatch,
    transcript: Path,
    quota_rc: int = 0,
    identity_transcript=_USE_TRANSCRIPT,
    ctx_rc: int = 0,
    ctx_output: str = "ESTADO: OK",
    mode_rc: int = 0,
    mode_output: str | None = None,
    raise_on: str | None = None,
):
    """Before: existe un transcript y un vuelo temporal.

    During: instala siblings observables que conservan la ruta CLI ejercida.
    After: devuelve las llamadas capturadas por cada componente.
    """
    calls = {"identity": [], "ctx": [], "quota": [], "mode": []}

    def resolve(thread_id, store_path, claude_home):
        calls["identity"].append((thread_id, store_path, claude_home))
        return {
            "native_id": "00000000-0000-4000-8000-000000000001",
            "transcript_path": (
                str(transcript)
                if identity_transcript is _USE_TRANSCRIPT
                else identity_transcript
            ),
            "fuente": "t3_store",
            "motivo": None,
        }

    def ctx_main(argv):
        calls["ctx"].append(list(argv))
        assert "--transcript" in argv
        assert "--marker" not in argv
        print(ctx_output)
        return ctx_rc

    def quota_main(argv):
        calls["quota"].append(list(argv))
        if quota_rc:
            print("QUOTA NO_MEDIDO monitor: sin monitor")
        else:
            print("QUOTA OK")
        return quota_rc

    def mode_main(argv):
        calls["mode"].append(list(argv))
        flight = Path(argv[argv.index("--flight-dir") + 1])
        if mode_output is None:
            mode = json.loads((flight / "stop_consult_mode.json").read_text())["mode"]
            print(f"stop_consult_mode: {mode}")
        else:
            print(mode_output)
        return mode_rc

    siblings = {
        "ctx_identity.py": _module(resolve=resolve),
        "ctx_acumulado.py": _module(main=ctx_main),
        "quota_tick.py": _module(main=quota_main),
        "stop_consult_mode.py": _module(main=mode_main),
    }

    def load_sibling(name):
        if name == raise_on:
            raise RuntimeError(f"sibling roto: {name}")
        return siblings[name]

    monkeypatch.setattr(HOOK, "_load_flight_sibling", load_sibling)
    return calls


def _prepare_manifest(flight: Path) -> dict:
    """Before: ``flight`` contiene la plantilla seleccionable.

    During: materializa el manifiesto mediante la API pública del hook.
    After: devuelve el resultado serializable de materialización.
    """
    template = (
        ROOT / "prompts" / "vuelo_pilares_templates" / "MANIFIESTO_ARRANQUE_ROLES.md"
    )
    return HOOK.materialize_manifest(flight, template_path=template)


def _measure(
    monkeypatch,
    tmp_path,
    quota_rc=0,
    mode="observe",
    identity_transcript=_USE_TRANSCRIPT,
    ctx_rc=0,
    ctx_output="ESTADO: OK",
    mode_rc=0,
    mode_output=None,
    raise_on=None,
):
    """Before: ``tmp_path`` es un contenedor hermetico de un vuelo.

    During: prepara el manifiesto y ejecuta el bloque completo.
    After: devuelve el resultado y las llamadas de los siblings.
    """
    flight = tmp_path / "vuelo"
    flight.mkdir()
    transcript = _write_fixture(flight, mode=mode)
    manifest = _prepare_manifest(flight)
    calls = _install_siblings(
        monkeypatch,
        transcript,
        quota_rc=quota_rc,
        identity_transcript=identity_transcript,
        ctx_rc=ctx_rc,
        ctx_output=ctx_output,
        mode_rc=mode_rc,
        mode_output=mode_output,
        raise_on=raise_on,
    )
    result = HOOK.arranque_medido(
        thread_id="thread-t3-1",
        flight_dir=flight,
        store_path=tmp_path / "store.sqlite",
        claude_home=tmp_path / "claude",
    )
    result["_manifest"] = manifest
    return result, calls


def test_b01_resuelve_por_identidad_y_pasa_transcript_explicito(monkeypatch, tmp_path):
    """Before: el transcript no contiene la frase literal de coordinadora.

    During: identidad T3 devuelve el transcript y ctx_acumulado recibe --transcript.
    After: el componente de contexto queda medido, con rc, valor y fuente.
    """
    result, calls = _measure(monkeypatch, tmp_path)

    context = result["componentes"]["contexto"]
    assert context["rc"] == 0
    assert context["valor"] == TRANSCRIPT_NAME
    assert context["fuente"] == "ctx_identity:t3_store -> ctx_acumulado --transcript"
    assert calls["identity"][0][0] == "thread-t3-1"
    assert calls["ctx"][0][calls["ctx"][0].index("--transcript") + 1] == str(
        tmp_path / "vuelo" / TRANSCRIPT_NAME
    )


def test_b01_identidad_sin_transcript_es_no_medido(monkeypatch, tmp_path):
    """Before: identidad T3 no resuelve transcript.

    During: el arranque intenta medir el contexto sin inventar una ruta.
    After: contexto devuelve rc 2, valor NO MEDIDO y causa nombrada.
    """
    result, _calls = _measure(monkeypatch, tmp_path, identity_transcript=None)

    context = result["componentes"]["contexto"]
    assert context["rc"] == 2
    assert context["valor"] == "NO MEDIDO"
    assert "transcript" in context["causa"].lower()


def test_b01_ctx_acumulado_no_medido_propaga_rc(monkeypatch, tmp_path):
    """Before: identidad resuelve, pero ctx_acumulado devuelve rc no cero.

    During: se ejecuta la ruta explícita --transcript con salida no verde.
    After: el componente conserva rc y causa, sin convertirlo en OK.
    """
    result, _calls = _measure(
        monkeypatch, tmp_path, ctx_rc=3, ctx_output="ESTADO: PREPARA"
    )

    context = result["componentes"]["contexto"]
    assert context["rc"] == 3
    assert context["valor"] == "NO MEDIDO"
    assert "PREPARA" in context["causa"]


def test_b02_cupo_sin_monitor_es_no_medido_explicito(monkeypatch, tmp_path):
    """Before: el monitor falta y el componente de cuota devuelve rc 9.

    During: el arranque conserva el rc y la causa textual del monitor ausente.
    After: no hay falso verde de cuota.
    """
    result, calls = _measure(monkeypatch, tmp_path, quota_rc=9)

    quota = result["componentes"]["cupo"]
    assert quota["rc"] == 9
    assert quota["valor"] == "NO MEDIDO"
    assert "monitor" in quota["causa"].lower()
    assert calls["quota"]


def test_b02_cupo_medido_con_exito_devuelve_valor_string(monkeypatch, tmp_path):
    """Before: el monitor devuelve ``QUOTA OK`` con rc cero.

    During: se materializa la rama de éxito del componente de cupo.
    After: ``valor`` es un string, no una lista derivada de un slice.
    """
    result, _calls = _measure(monkeypatch, tmp_path, quota_rc=0)

    quota = result["componentes"]["cupo"]
    assert quota["rc"] == 0
    assert isinstance(quota["valor"], str)
    assert quota["valor"] == "QUOTA OK"


def test_b03_modo_vigente_se_lee_del_estado(monkeypatch, tmp_path):
    """Before: el estado del vuelo declara ``block``.

    During: se ejecuta la lectura de modo contra ese estado.
    After: la cita expuesta cambia con el estado, sin literal de prompt.
    """
    result, calls = _measure(monkeypatch, tmp_path, mode="block")

    mode = result["componentes"]["modo_consulta"]
    assert mode["rc"] == 0
    assert mode["valor"] == "block"
    assert mode["fuente"] == "stop_consult_mode:status"
    assert "--mode" not in calls["mode"][0]


def test_b03_modo_sin_formato_es_no_medido(monkeypatch, tmp_path):
    """Before: el lector devuelve rc cero sin el formato de modo contratado.

    During: se procesa una salida que no contiene stop_consult_mode: <modo>.
    After: el componente fuerza rc no cero y valor NO MEDIDO.
    """
    result, _calls = _measure(monkeypatch, tmp_path, mode_output="MODO VIGENTE observe")

    mode = result["componentes"]["modo_consulta"]
    assert mode["rc"] != 0
    assert mode["valor"] == "NO MEDIDO"


def test_b04_agregado_es_el_peor_rc(monkeypatch, tmp_path):
    """Before: contexto y modo están verdes, pero cupo está no medido.

    During: se agregan los tres rc sin ocultar el componente rojo.
    After: el rc global es el peor y cada detalle conserva su fuente.
    """
    result, _calls = _measure(monkeypatch, tmp_path, quota_rc=9)

    assert result["rc"] == 9
    assert result["componentes"]["contexto"]["rc"] == 0
    assert result["componentes"]["cupo"]["rc"] == 9
    assert result["componentes"]["modo_consulta"]["rc"] == 0
    assert all(item["fuente"] for item in result["componentes"].values())


def test_b05_manifiesto_materializado_tiene_ruta_y_hash_estables(monkeypatch, tmp_path):
    """Before: no existe instancia del manifiesto en el vuelo temporal.

    During: se materializa dos veces y luego se elimina para comprobar el bloqueo.
    After: ruta y hash son estables; ausencia produce un componente no medido.
    """
    flight = tmp_path / "vuelo"
    flight.mkdir()
    template = (
        ROOT / "prompts" / "vuelo_pilares_templates" / "MANIFIESTO_ARRANQUE_ROLES.md"
    )
    first = HOOK.materialize_manifest(flight, template_path=template)
    second = HOOK.materialize_manifest(flight, template_path=template)
    assert first["ruta"] == second["ruta"]
    assert first["sha256"] == second["sha256"]
    assert Path(first["ruta"]).is_file()
    assert "<flight>" not in Path(first["ruta"]).read_text(encoding="utf-8")

    transcript = _write_fixture(flight)
    _install_siblings(monkeypatch, transcript)
    Path(first["ruta"]).unlink()
    result = HOOK.arranque_medido(
        thread_id="thread-t3-1",
        flight_dir=flight,
        store_path=tmp_path / "store.sqlite",
        claude_home=tmp_path / "claude",
    )
    assert result["componentes"]["manifiesto"]["rc"] != 0
    assert "ausente" in result["componentes"]["manifiesto"]["causa"].lower()
    assert result["rc"] != 0


def test_b06_ordena_definicion_desde_message_ids_verificados(monkeypatch, tmp_path):
    """Before: las secciones 8 y 9 contienen dos messageId UUID verificables.

    During: el arranque deriva la definición leyendo el registro temporal.
    After: ambos identificadores y su fuente quedan visibles y reproducibles.
    """
    result, _calls = _measure(monkeypatch, tmp_path)

    orders = result["ordenes_verificadas"]
    assert [item["messageId"] for item in orders["items"]] == list(ORDER_IDS)
    assert all(UUID(item["messageId"]) for item in orders["items"])
    assert orders["fuente"].endswith("OPERACION_EN_CURSO_CO-281.md")
    assert "medir antes de decidir" in orders["definicion"].lower()


def test_b06_message_id_invalido_se_excluye_de_la_derivacion(monkeypatch, tmp_path):
    """Before: una orden del registro pierde su messageId UUID verificable.

    During: se reproduce el arranque con un identificador inválido en sección 8.
    After: la orden inválida no entra en la definición derivada.
    """
    flight = tmp_path / "vuelo"
    flight.mkdir()
    transcript = _write_fixture(flight)
    operation = flight / "diseno" / "OPERACION_EN_CURSO_CO-281.md"
    operation.write_text(
        operation.read_text(encoding="utf-8").replace(ORDER_IDS[0], "not-a-uuid"),
        encoding="utf-8",
    )
    _prepare_manifest(flight)
    _install_siblings(monkeypatch, transcript)

    result = HOOK.arranque_medido(
        thread_id="thread-t3-1",
        flight_dir=flight,
        store_path=tmp_path / "store.sqlite",
        claude_home=tmp_path / "claude",
    )

    orders = result["ordenes_verificadas"]
    assert [item["messageId"] for item in orders["items"]] == [ORDER_IDS[1]]
    assert "not-a-uuid" not in orders["definicion"]


def test_b06_sin_message_ids_rompe_la_derivacion(monkeypatch, tmp_path):
    """Before: ninguna orden de las secciones 8 y 9 tiene UUID verificable.

    During: se reproduce el arranque con ambos messageId sustituidos por texto.
    After: la derivacion declara NO MEDIDO y el agregado queda no-cero.
    """
    flight = tmp_path / "vuelo"
    flight.mkdir()
    transcript = _write_fixture(flight)
    operation = flight / "diseno" / "OPERACION_EN_CURSO_CO-281.md"
    operation.write_text(
        operation.read_text(encoding="utf-8")
        .replace(ORDER_IDS[0], "sin-id-1")
        .replace(ORDER_IDS[1], "sin-id-2"),
        encoding="utf-8",
    )
    _prepare_manifest(flight)
    _install_siblings(monkeypatch, transcript)

    result = HOOK.arranque_medido(
        thread_id="thread-t3-1",
        flight_dir=flight,
        store_path=tmp_path / "store.sqlite",
        claude_home=tmp_path / "claude",
    )

    orders = result["ordenes_verificadas"]
    assert orders["rc"] == 1
    assert orders["definicion"] == "NO MEDIDO"
    assert result["rc"] != 0


def test_cli_arranque_medido_emite_json(monkeypatch, tmp_path, capsys):
    """Before: los siblings y el manifiesto están disponibles.

    During: se invoca el subcomando con rutas explícitas.
    After: stdout contiene el bloque JSON y main devuelve el peor rc.
    """
    flight = tmp_path / "vuelo"
    flight.mkdir()
    transcript = _write_fixture(flight)
    _prepare_manifest(flight)
    _install_siblings(monkeypatch, transcript)

    rc = HOOK.main(
        [
            "--arranque-medido",
            "--thread-id",
            "thread-t3-1",
            "--flight-dir",
            str(flight),
            "--store-path",
            str(tmp_path / "store.sqlite"),
            "--claude-home",
            str(tmp_path / "claude"),
        ]
    )
    output = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert output["rc"] == 0
    assert output["componentes"]["contexto"]["valor"] == TRANSCRIPT_NAME


def test_cli_arranque_medido_no_traga_excepcion_como_sessionstart(
    monkeypatch, tmp_path, capsys
):
    """Before: un sibling falla al cargarse durante el CLI medido.

    During: main ejecuta la rama explícita con el loader roto.
    After: devuelve rc 2 y JSON de error, nunca payload SessionStart rc 0.
    """
    flight = tmp_path / "vuelo"
    flight.mkdir()
    transcript = _write_fixture(flight)
    _prepare_manifest(flight)
    _install_siblings(monkeypatch, transcript, raise_on="quota_tick.py")

    rc = HOOK.main(
        [
            "--arranque-medido",
            "--thread-id",
            "thread-t3-1",
            "--flight-dir",
            str(flight),
            "--store-path",
            str(tmp_path / "store.sqlite"),
            "--claude-home",
            str(tmp_path / "claude"),
        ]
    )

    output = json.loads(capsys.readouterr().out)
    assert rc == 2
    assert output["rc"] == 2
    assert output["componentes"] == {}
    assert "RuntimeError" in output["causa"]
    assert "hookSpecificOutput" not in output
