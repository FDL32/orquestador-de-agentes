"""Pruebas del ciclo v2 de workers IM/TR y de su interfaz CLI."""

import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest


PATH = Path(
    os.environ.get("ACCOUNT_CYCLE_UNDER_TEST")
    or Path(__file__).resolve().parents[2] / "scripts" / "flight" / "account_cycle.py"
)


def load_module():
    """Carga el guard por ruta sin registrarlo en ``sys.modules``.

    Before: la prueba necesita ejecutar el mismo módulo que carga producción.
    During: ``exec_module`` evalúa el archivo sin efectos de import globales.
    After: devuelve el módulo aislado para la prueba actual.
    """
    spec = importlib.util.spec_from_file_location("account_cycle_ut", PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def state(**changes):
    """Construye un estado v2 aislado.

    Before: ``changes`` contiene solo las transiciones que requiere el caso.
    During: copia profundamente el esquema inicial del módulo.
    After: devuelve un diccionario modificable sin compartir listas.
    """
    module = load_module()
    value = json.loads(json.dumps(module.ESTADO_INICIAL))
    value.update(changes)
    return value


def readings(
    pct=50,
    weekly_pct=20,
    now=1000,
    resets=2000,
    weekly_resets=3000,
    refugio_pct=50,
    refugio_weekly_pct=50,
    roster_sha12=None,
):
    """Construye una lectura numérica para ``decide``.

    Before: los porcentajes y resets representan una lectura externa.
    During: reúne también la cuota observada de brabander y la identidad de roster.
    After: devuelve el mapa con la forma que consume el guard.
    """
    return {
        "pct": pct,
        "weekly_pct": weekly_pct,
        "resets": resets,
        "weekly_resets": weekly_resets,
        "checked_at": now,
        "refugio_pct": refugio_pct,
        "refugio_weekly_pct": refugio_weekly_pct,
        "roster_sha12": roster_sha12,
    }


def action_pair(result):
    """Extrae tipo y ejecutor de una decisión.

    Before: ``result`` es el par estado/acción devuelto por ``decide``.
    During: selecciona solo los campos de identidad de la acción.
    After: devuelve una tupla estable para aserciones de transición.
    """
    return result[1]["tipo"], result[1]["ejecutor"]


def test_c01_estado_inicial_v2_exacto():
    """Before: el ciclo debe comenzar sin campos de madre/hija.

    During: compara el esquema completo y los defaults del revisor IM.
    After: el estado inicial cumple literalmente el contrato v2 de 18 claves.
    """
    module = load_module()
    expected = {
        "version",
        "sujeto",
        "ejecutor",
        "workers_en_refugio",
        "parados_pendientes",
        "agotada",
        "despertar_en",
        "reintentos",
        "lecturas",
        "roster_sha12",
        "cycle_id",
        "tasa_razon",
        "motivo",
        "revisor_im_en_refugio",
        "revisor_im_cuenta",
        "revisor_im_fase",
        "revisor_im_relevo",
        "revisor_im_retorno",
    }
    assert set(module.ESTADO_INICIAL) == expected
    assert len(module.ESTADO_INICIAL) == 18
    assert module.ESTADO_INICIAL["version"] == 2
    assert module.ESTADO_INICIAL["sujeto"] == "workers_im_tr"
    assert module.ESTADO_INICIAL["ejecutor"] == "coordinadora"
    assert module.ESTADO_INICIAL["workers_en_refugio"] is False
    assert module.ESTADO_INICIAL["parados_pendientes"] is False
    assert module.ESTADO_INICIAL["revisor_im_en_refugio"] is False
    assert module.ESTADO_INICIAL["revisor_im_cuenta"] is None
    assert module.ESTADO_INICIAL["revisor_im_fase"] is None
    assert module.ESTADO_INICIAL["revisor_im_relevo"] is None
    assert module.ESTADO_INICIAL["revisor_im_retorno"] is None


def test_c02_eventos_v2_y_eventos_legacy_rechazados():
    """Before: la coordinadora comunica eventos v2 en lugar de madre/hija.

    During: aplica parada, movimiento, reanudación y retorno, y prueba tres eventos retirados.
    After: las transiciones son idempotentes y los nombres v1 levantan ``ValueError``.
    """
    module = load_module()
    parked, parked_action = module.decide(
        readings(50, 20), state(), 1000, ["worker_parado"]
    )
    assert parked["parados_pendientes"] is True
    assert parked_action["tipo"] == "MOVE_WORKERS_REFUGE_Y_PROGRAMAR_DESPERTAR"
    refuge, _ = module.decide(
        readings(50, 20, resets=2000), parked, 1000, ["workers_en_refugio"]
    )
    assert refuge["workers_en_refugio"] is True
    assert refuge["despertar_en"] == 2060
    resumed, _ = module.decide(readings(50, 20), refuge, 1000, ["workers_reanudados"])
    assert resumed["parados_pendientes"] is False
    returned, _ = module.decide(
        readings(50, 20), refuge, 1000, ["workers_en_preferida"]
    )
    assert returned["workers_en_refugio"] is False
    assert returned["agotada"] is None
    for event in ("madre_en_refugio", "hija_en_refugio", "madre_en_preferida"):
        with pytest.raises(ValueError, match="evento desconocido"):
            module.decide(readings(), state(), 1000, [event])


@pytest.mark.parametrize(
    "event",
    ["madre_en_refugio", "hija_en_refugio", "madre_en_preferida"],
)
def test_c02_cli_eventos_legacy_rc2(event):
    """Before: un evento v1 ya no forma parte de la CLI.

    During: entrega el evento retirado al parser de producción.
    After: argparse termina con rc 2 antes de leer ningún estado real.
    """
    with pytest.raises(SystemExit) as caught:
        load_module().main(["--evento", event])
    assert caught.value.code == 2


def test_c03_acciones_forma_ejecutor_y_reanudar():
    """Before: las acciones válidas deben describir solo workers y coordinadora.

    During: inspecciona acciones terminales, de espera y de movimiento.
    After: el conjunto y la clave ``reanudar_parados`` coinciden exactamente.
    """
    module = load_module()
    expected = {
        "NONE",
        "ESPERAR",
        "MOVE_WORKERS_REFUGE_Y_PROGRAMAR_DESPERTAR",
        "REINTENTAR_DESPERTAR",
        "AVISAR_RESET_NO_OBSERVADO",
        "MOVE_WORKERS_PREFERIDA",
        "REVIVIR_WORKERS_PARADOS",
        "REFUGIO_AGOTADO_CON_WORKERS",
        "AMBAS_AGOTADAS",
        "DESPERTAR_NO_EJECUTADO",
        "ABORTAR_CICLO_Y_AVISAR",
    }
    assert expected == module.ACCIONES_VALIDAS
    move_state, move = module.decide(readings(100, 20), state(), 1000, [])
    assert move["tipo"] == "MOVE_WORKERS_REFUGE_Y_PROGRAMAR_DESPERTAR"
    assert move["ejecutor"] == "coordinadora"
    assert move["reanudar_parados"] is True
    _, manual = module.decide(
        readings(50, 20), state(workers_en_refugio=True), 1000, []
    )
    assert manual["tipo"] == "MOVE_WORKERS_PREFERIDA"
    assert manual["reanudar_parados"] is True
    _, parked = module.decide(
        readings(50, 20),
        state(workers_en_refugio=True, parados_pendientes=True),
        1000,
        [],
    )
    assert parked["tipo"] == "REVIVIR_WORKERS_PARADOS"
    assert parked["reanudar_parados"] is True
    assert {move["tipo"], manual["tipo"], parked["tipo"]}.issubset(expected)
    assert all(
        "madre" not in value.lower() and "hija" not in value.lower()
        for value in expected
    )
    assert all(
        action["ejecutor"] == "coordinadora" for action in (move, manual, parked)
    )
    assert move_state["despertar_en"] == 2060


@pytest.mark.parametrize(
    "pct,weekly,expected",
    [
        (100, 20, "MOVE_WORKERS_REFUGE_Y_PROGRAMAR_DESPERTAR"),
        (20, 100, "MOVE_WORKERS_REFUGE_Y_PROGRAMAR_DESPERTAR"),
        (99, 99, "NONE"),
        (95, 95, "NONE"),
        (50, 97, "NONE"),
    ],
)
def test_c04_salida_solo_al_agotarse(pct, weekly, expected):
    """Before: los porcentajes intermedios no son un criterio de salida.

    During: decide desde preferida con límites y valores cercanos al límite.
    After: solo el agotamiento terminal solicita el movimiento a refugio.
    """
    module = load_module()
    result = module.decide(readings(pct, weekly), state(), 1000, [])
    assert result[1]["tipo"] == expected
    if expected != "NONE":
        assert result[1]["ejecutor"] == "coordinadora"


@pytest.mark.parametrize("event", ["limite", "limite_semanal", "worker_parado"])
def test_c04_eventos_de_agotamiento_mueven_workers(event):
    """Before: un evento externo puede observar agotamiento antes que la cache.

    During: procesa cada evento con una lectura todavía inferior a 100.
    After: el estado fija la ventana y solicita mover workers a brabander.
    """
    module = load_module()
    result = module.decide(
        readings(50, 20, resets=2000, weekly_resets=3000), state(), 1000, [event]
    )
    assert result[1]["tipo"] == "MOVE_WORKERS_REFUGE_Y_PROGRAMAR_DESPERTAR"
    assert result[1]["ejecutor"] == "coordinadora"
    assert result[0]["agotada"] in {"5h", "semanal"}


def test_c05_semanal_mueve_a_refugio_y_programa_reset_semanal():
    """Before: la ventana semanal se agota mientras la de cinco horas conserva saldo.

    During: decide con weekly_pct 100 y reset semanal observado.
    After: el movimiento se produce en un paso y el wake es reset semanal más 60.
    """
    module = load_module()
    result = module.decide(
        readings(20, 100, resets=2000, weekly_resets=3000), state(), 1000, []
    )
    assert result[1]["tipo"] == "MOVE_WORKERS_REFUGE_Y_PROGRAMAR_DESPERTAR"
    assert result[0]["agotada"] == "semanal"
    assert result[0]["despertar_en"] == 3060
    assert result[1]["wake_at"] == 3060


def test_c06_despertar_retorna_en_un_paso_y_reinicia_con_evento():
    """Before: workers están en refugio y la ventana agotada ya despertó.

    During: decide el retorno y registra después la confirmación de preferida.
    After: hay un único MOVE y el evento limpia el ciclo de espera completo.
    """
    module = load_module()
    waiting = state(
        workers_en_refugio=True, agotada="5h", despertar_en=1000, reintentos=0
    )
    before, before_action = module.decide(readings(50, 97, now=900), waiting, 900, [])
    assert action_pair((before, before_action)) == ("ESPERAR", None)
    returned, returned_action = module.decide(
        readings(50, 97, now=1001), waiting, 1001, []
    )
    assert returned_action["tipo"] == "MOVE_WORKERS_PREFERIDA"
    assert returned_action["reanudar_parados"] is True
    clean, clean_action = module.decide(
        readings(50, 97), returned, 1001, ["workers_en_preferida"]
    )
    assert clean_action["tipo"] == "NONE"
    assert clean["workers_en_refugio"] is False
    assert clean["agotada"] is None
    assert clean["despertar_en"] is None
    assert clean["reintentos"] == 0
    assert clean["motivo"] is None


def test_c06_reintenta_cinco_veces_y_alega_reset_no_observado():
    """Before: la cuota de la ventana agotada sigue por encima del retorno seguro.

    During: avanza cada wake en 120 segundos hasta consumir cinco reintentos.
    After: el sexto tick avisa sin inventar otro movimiento.
    """
    module = load_module()
    current = state(
        workers_en_refugio=True, agotada="5h", despertar_en=1000, reintentos=0
    )
    for attempt in range(1, 6):
        now = current["despertar_en"] + 1
        current, action = module.decide(readings(90, 97, now=now), current, now, [])
        assert action["tipo"] == "REINTENTAR_DESPERTAR"
        assert action["wake_at"] == 1000 + attempt * 120
        assert current["reintentos"] == attempt
    now = current["despertar_en"] + 1
    current, action = module.decide(readings(90, 97, now=now), current, now, [])
    assert action["tipo"] == "AVISAR_RESET_NO_OBSERVADO"
    assert current["reintentos"] == 5


def test_c06_latch_semanal_y_retorno_tardio():
    """Before: el latch semanal solo es aplicable a una espera semanal.

    During: contrasta espera previa al reset, retorno posterior y retorno tardío.
    After: cinco-horas ignora weekly_pct alto y el retorno tardío queda anotado.
    """
    module = load_module()
    weekly = state(workers_en_refugio=True, agotada="semanal", despertar_en=1100)
    before, action = module.decide(
        readings(50, 97, now=940, weekly_resets=1000), weekly, 940, []
    )
    assert action["tipo"] == "ESPERAR"
    _, action = module.decide(
        readings(50, 10, now=1160, weekly_resets=1000), weekly, 1160, []
    )
    assert action["tipo"] == "MOVE_WORKERS_PREFERIDA"
    _, action = module.decide(
        readings(50, 97, now=1001),
        state(workers_en_refugio=True, agotada="5h", despertar_en=900),
        1001,
        [],
    )
    assert action["tipo"] == "MOVE_WORKERS_PREFERIDA"
    late, action = module.decide(
        readings(50, 20, now=1701),
        state(workers_en_refugio=True, agotada="5h", despertar_en=1000),
        1701,
        [],
    )
    assert action["tipo"] == "MOVE_WORKERS_PREFERIDA"
    assert late["motivo"] == "retorno-tardio"
    assert before["workers_en_refugio"] is True


def test_f01_reclasifica_5h_a_semanal_en_refugio():
    """Before: la ventana de cinco horas esta agotada y la semanal llega al 100.

    During: decide reevalua la ventana semanal con workers en refugio y reset observado.
    After: reclasifica el agotamiento, reinicia reintentos y espera al reset semanal.
    """
    module = load_module()
    weekly_reset = 2000
    nuevo, action = module.decide(
        readings(
            pct=0,
            weekly_pct=100,
            now=1000,
            resets=990,
            weekly_resets=weekly_reset,
        ),
        state(
            workers_en_refugio=True,
            agotada="5h",
            despertar_en=990,
            reintentos=3,
        ),
        1000,
        [],
    )
    assert action["tipo"] != "MOVE_WORKERS_PREFERIDA"
    assert nuevo["agotada"] == "semanal"
    assert nuevo["despertar_en"] == weekly_reset + 60
    assert nuevo["reintentos"] == 0


def test_f02_reclasificacion_semanal_sin_reset_alega_reset_no_observado():
    """Before: la semanal llega al 100 mientras el reset semanal no se observa.

    During: decide procesa una espera de cinco horas con ``weekly_resets`` nulo.
    After: informa de la ausencia del reset y no inventa un despertar.
    """
    module = load_module()
    nuevo, action = module.decide(
        readings(pct=0, weekly_pct=100, now=1000, resets=990, weekly_resets=None),
        state(
            workers_en_refugio=True,
            agotada="5h",
            despertar_en=990,
            reintentos=3,
        ),
        1000,
        [],
    )
    assert action["tipo"] == "AVISAR_RESET_NO_OBSERVADO"
    assert nuevo["despertar_en"] == 990


def test_f03_cuota_semanal_97_no_reclasifica_5h():
    """Before: la espera de cinco horas sigue activa con una cuota semanal del 97.

    During: decide procesa el wake ya vencido sin alcanzar el umbral terminal semanal.
    After: conserva la ventana, el wake y los reintentos, y autoriza el retorno.
    """
    module = load_module()
    nuevo, action = module.decide(
        readings(pct=50, weekly_pct=97, now=1000, resets=990, weekly_resets=2000),
        state(
            workers_en_refugio=True,
            agotada="5h",
            despertar_en=990,
            reintentos=3,
        ),
        1000,
        [],
    )
    assert action["tipo"] == "MOVE_WORKERS_PREFERIDA"
    assert nuevo["agotada"] == "5h"
    assert nuevo["despertar_en"] == 990
    assert nuevo["reintentos"] == 3


def test_f09_ambas_agotadas_precede_reclasificacion_en_refugio():
    """Before: preferida y refugio estan agotadas durante una espera de cinco horas.

    During: decide evalua el terminal de ambas cuentas antes de la reclasificacion semanal.
    After: devuelve ``AMBAS_AGOTADAS`` y conserva ``agotada`` en ``5h``.
    """
    module = load_module()
    nuevo, action = module.decide(
        readings(
            pct=0,
            weekly_pct=100,
            now=1000,
            resets=990,
            weekly_resets=2000,
            refugio_pct=100,
            refugio_weekly_pct=20,
        ),
        state(
            workers_en_refugio=True,
            agotada="5h",
            despertar_en=990,
            reintentos=3,
        ),
        1000,
        [],
    )
    assert action["tipo"] == "AMBAS_AGOTADAS"
    assert nuevo["agotada"] == "5h"


def test_f04_salida_fresca_con_ambas_ventanas_agotadas():
    """Before: el estado inicial observa agotadas las ventanas de cinco horas y semanal.

    During: decide mueve los workers al refugio y selecciona el reset semanal.
    After: programa exactamente el despertar semanal mas 60 segundos.
    """
    module = load_module()
    weekly_reset = 2000
    nuevo, action = module.decide(
        readings(
            pct=100,
            weekly_pct=100,
            now=1000,
            resets=990,
            weekly_resets=weekly_reset,
        ),
        state(),
        1000,
        [],
    )
    assert action["tipo"] == "MOVE_WORKERS_REFUGE_Y_PROGRAMAR_DESPERTAR"
    assert nuevo["agotada"] == "semanal"
    assert nuevo["despertar_en"] == weekly_reset + 60
    assert action["wake_at"] == weekly_reset + 60


def test_c07_revive_workers_parados_antes_del_wake_y_hasta_confirmacion():
    """Before: hay workers parados aunque el wake todavía no haya llegado.

    During: decide dos ticks y luego aplica el evento de reanudación.
    After: cada tick pendiente revivirá y nunca se convierte en ESPERAR.
    """
    module = load_module()
    pending = state(
        workers_en_refugio=True,
        parados_pendientes=True,
        agotada="5h",
        despertar_en=2000,
    )
    first, first_action = module.decide(readings(now=1000), pending, 1000, [])
    _, second_action = module.decide(readings(now=1001), pending, 1001, [])
    assert first_action["tipo"] == "REVIVIR_WORKERS_PARADOS"
    assert second_action["tipo"] == "REVIVIR_WORKERS_PARADOS"
    assert first_action["reanudar_parados"] is True
    assert first["parados_pendientes"] is True
    resumed, resumed_action = module.decide(
        readings(now=1002), pending, 1002, ["workers_reanudados"]
    )
    assert resumed["parados_pendientes"] is False
    assert resumed_action["tipo"] == "ESPERAR"
    moved, moved_action = module.decide(
        readings(50, 20), state(parados_pendientes=True), 1000, ["worker_parado"]
    )
    assert moved_action["tipo"] == "MOVE_WORKERS_REFUGE_Y_PROGRAMAR_DESPERTAR"
    assert moved_action["reanudar_parados"] is True
    assert moved["parados_pendientes"] is True


@pytest.mark.parametrize(
    "pct,weekly,expected",
    [(50, 97, "MOVE_WORKERS_PREFERIDA"), (86, 50, "NONE"), (50, 100, "NONE")],
)
def test_c08_retorno_manual_solo_con_saldo(pct, weekly, expected):
    """Before: workers están en refugio sin agotamiento ni wake programado.

    During: decide con saldo suficiente, cuota 5h alta o semanal agotada.
    After: solo el primer caso autoriza el retorno manual.
    """
    module = load_module()
    _, action = module.decide(
        readings(pct, weekly), state(workers_en_refugio=True), 1000, []
    )
    assert action["tipo"] == expected


def test_c09_terminales_preservan_estado_y_usar_coordinadora():
    """Before: una cuenta o el roster pueden impedir cualquier movimiento seguro.

    During: evalúa ambas agotadas, refugio agotado y roster divergente.
    After: las tres acciones son terminales, no reaniman y no mutan los latches.
    """
    module = load_module()
    base = state(
        workers_en_refugio=True,
        parados_pendientes=True,
        agotada="5h",
        despertar_en=2000,
        reintentos=3,
    )
    both, both_action = module.decide(
        readings(100, 100, refugio_pct=100, refugio_weekly_pct=100), base, 1000, []
    )
    refuge, refuge_action = module.decide(
        readings(50, 20, refugio_pct=100, refugio_weekly_pct=20),
        state(workers_en_refugio=True, parados_pendientes=True),
        1000,
        [],
    )
    _, abort_action = module.decide(
        readings(50, 20, roster_sha12="other"), state(roster_sha12="saved"), 1000, []
    )
    assert both_action["tipo"] == "AMBAS_AGOTADAS"
    assert refuge_action["tipo"] == "REFUGIO_AGOTADO_CON_WORKERS"
    assert abort_action["tipo"] == "ABORTAR_CICLO_Y_AVISAR"
    for action in (both_action, refuge_action, abort_action):
        assert action["ejecutor"] == "coordinadora"
        assert action["reanudar_parados"] is False
        assert "MOVE" not in action["tipo"]
    for key in ("agotada", "despertar_en", "reintentos", "parados_pendientes"):
        assert both[key] == base[key]
    assert refuge["agotada"] is None
    assert refuge["despertar_en"] is None
    assert refuge["reintentos"] == 0
    assert refuge["parados_pendientes"] is True


def test_c10_interfaz_y_carga_por_ruta_sin_sys_modules():
    """Before: 241a consume las cuentas y carga el módulo por ruta.

    During: carga el comprobador y ejecuta su loader sin registrar el módulo.
    After: las constantes y la restricción de subagentes mantienen el contrato.
    """
    module = load_module()
    assert module.PREFERIDA == "alvarovans"
    assert module.REFUGIO == "brabander"
    assert module.subagentes_largos_claude_permitidos("A") is True
    assert module.subagentes_largos_claude_permitidos("C") is True
    assert module.subagentes_largos_claude_permitidos("D") is True
    assert module.subagentes_largos_claude_permitidos("B") is False
    assert module.subagentes_largos_claude_permitidos(None) is False
    spec = importlib.util.spec_from_file_location(
        "check_cell_conformance_ut",
        Path(__file__).resolve().parents[2]
        / "scripts"
        / "flight"
        / "check_cell_conformance.py",
    )
    conformance = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(conformance)
    loaded = conformance._load_account_cycle_module()
    assert loaded.PREFERIDA == module.PREFERIDA
    assert loaded.REFUGIO == module.REFUGIO


def _run_cli(tmp_path, cache, state_value, *extra):
    """Ejecuta el CLI con rutas aisladas y devuelve el proceso completo.

    Before: ``cache`` y ``state_value`` son fixtures temporales del caso.
    During: materializa ambos y omite las variables de estado reales del entorno.
    After: devuelve stdout, stderr y rc del proceso de producción.
    """
    tmp_path.mkdir(parents=True, exist_ok=True)
    cache_path = tmp_path / "cache.json"
    state_path = tmp_path / "state.json"
    if cache is not None:
        cache_path.write_text(json.dumps(cache), encoding="utf-8")
    if state_value is not None:
        state_path.write_text(json.dumps(state_value), encoding="utf-8")
    env = {
        key: value
        for key, value in os.environ.items()
        if key
        not in {
            "ACCOUNT_CYCLE_STATE",
            "CC_USAGE_CACHE",
            "FLIGHT_ROSTER_PATH",
            "FLIGHT_ROSTER",
            "PYTHONIOENCODING",
            "PYTHONUTF8",
        }
    }
    args = [sys.executable, str(PATH)]
    if cache is not None:
        args.extend(["--cache", str(cache_path)])
    args.extend(["--estado", str(state_path), *extra])
    return subprocess.run(args, capture_output=True, text=True, check=False, env=env)


def _run_cli_files(cache_path, state_path, *extra):
    """Ejecuta el CLI con ficheros ya materializados en ``tmp_path``.

    Before: cache y estado son rutas de prueba existentes y aisladas.
    During: invoca el mismo subprocess de producción sin heredar rutas reales del entorno.
    After: devuelve stdout, stderr y código real para aserciones fail-closed.
    """
    env = {
        key: value
        for key, value in os.environ.items()
        if key
        not in {
            "ACCOUNT_CYCLE_STATE",
            "CC_USAGE_CACHE",
            "FLIGHT_ROSTER_PATH",
            "FLIGHT_ROSTER",
            "PYTHONIOENCODING",
            "PYTHONUTF8",
        }
    }
    return subprocess.run(
        [
            sys.executable,
            str(PATH),
            "--cache",
            str(cache_path),
            "--estado",
            str(state_path),
            *extra,
        ],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )


def _write_state(tmp_path, value):
    """Escribe un estado v2 controlado para una prueba de subprocess.

    Before: ``value`` es un mapa serializable construido por ``state``.
    During: lo persiste bajo el directorio temporal de pytest.
    After: devuelve la ruta que consumirá la CLI sin modificar el repositorio.
    """
    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps(value), encoding="utf-8")
    return state_path


def _phase_c_state(wake_at):
    """Construye el estado v2 completo de tolerancia Fase C.

    Before: ``wake_at`` es un despertar numérico futuro.
    During: declara workers refugiados y agotamiento semanal, sin campos v1.
    After: devuelve un estado apto para las pruebas de cache tolerante.
    """
    return state(workers_en_refugio=True, agotada="semanal", despertar_en=wake_at)


def _materialize_window_cache(tmp_path, window):
    """Materializa una cache preferida con identidad explícita de ventana.

    Before: ``window`` es el valor bajo prueba y puede ser escalar o inválido.
    During: escribe porcentajes, resets y timestamp frescos junto a la ventana.
    After: devuelve una ruta de cache aislada para el CLI real.
    """
    now = time.time()
    cache = {
        "alvarovans": {
            "pct": 50,
            "weekly_pct": 20,
            "resets": now + 600,
            "weekly_resets": now + 3600,
            "checked_at": now - 60,
            "ventana": window,
        }
    }
    path = tmp_path / "window-cache.json"
    path.write_text(json.dumps(cache), encoding="utf-8")
    return path


def _phase_c_cache(now):
    """Crea una cache fresca de brabander y tolerable de preferida.

    Before: la fase C requiere datos completos del refugio.
    During: deja resets preferidos nulos y la lectura preferida antigua.
    After: devuelve una fixture que solo pasa con el predicado v2 completo.
    """
    return {
        "alvarovans": {
            "pct": 40,
            "weekly_pct": 97,
            "resets": None,
            "weekly_resets": None,
            "checked_at": now - 1800,
        },
        "brabander": {
            "pct": 30,
            "weekly_pct": 20,
            "resets": now + 1000,
            "weekly_resets": now + 2000,
            "checked_at": now - 60,
        },
    }


def test_c03_cli_emite_reanudar_parados_en_movimiento(tmp_path):
    """Before: la CLI debe transportar la forma completa de la acción v2.

    During: ejecuta el caso productivo de agotamiento con una cache temporal.
    After: el JSON incluye ``reanudar_parados: true`` junto al movimiento.
    """
    now = time.time()
    cache = {
        "alvarovans": {
            "pct": 100,
            "weekly_pct": 20,
            "resets": now + 1000,
            "weekly_resets": now + 2000,
            "checked_at": now - 60,
        }
    }
    result = _run_cli(tmp_path, cache, None)
    payload = json.loads(result.stdout)
    assert result.returncode == 10
    assert payload["accion"] == "MOVE_WORKERS_REFUGE_Y_PROGRAMAR_DESPERTAR"
    assert payload["reanudar_parados"] is True


def test_c11_cache_fase_c_exige_workers_refugio_y_refugio_fresco(tmp_path):
    """Before: la excepción acotada solo vale para fase C v2 completa.

    During: prueba el caso válido y falsea cada predicado de estado y la frescura del refugio.
    After: solo el caso completo espera rc 0; los demás fallan cerrado con rc 9.
    """
    now = time.time()
    valid = state(workers_en_refugio=True, agotada="semanal", despertar_en=now + 3600)
    result = _run_cli(tmp_path / "valid", _phase_c_cache(now), valid)
    assert result.returncode == 0
    assert json.loads(result.stdout)["accion"] == "ESPERAR"
    cases = [
        state(workers_en_refugio=False, agotada="semanal", despertar_en=now + 3600),
        state(workers_en_refugio=True, agotada="5h", despertar_en=now + 3600),
        state(workers_en_refugio=True, agotada="semanal", despertar_en=now - 1),
    ]
    for index, candidate in enumerate(cases):
        result = _run_cli(tmp_path / f"bad-{index}", _phase_c_cache(now), candidate)
        assert result.returncode == 9
        assert json.loads(result.stdout)["accion"] == "NONE"
    stale = _phase_c_cache(now)
    stale["brabander"]["checked_at"] = now - 1500
    result = _run_cli(tmp_path / "stale", stale, valid)
    assert result.returncode == 9
    assert json.loads(result.stdout)["accion"] == "NONE"


def test_c12_estado_v1_rechazado_sin_escritura_y_ruta_nueva_v2(tmp_path):
    """Before: existe una copia temporal del estado v1 detenido.

    During: ejecuta la CLI con ``--guardar`` y después sobre una ruta ausente.
    After: v1 conserva bytes y rc 9; una ruta nueva se guarda como estado v2.
    """
    now = time.time()
    cache = _phase_c_cache(now)
    cache["alvarovans"]["resets"] = now + 1000
    cache["alvarovans"]["weekly_resets"] = now + 2000
    old = {
        "version": 1,
        "madre_en_refugio": True,
        "hija_en_refugio": True,
        "agotada": "5h",
        "despertar_en": now + 3600,
    }
    old_result = _run_cli(tmp_path / "old", cache, old, "--guardar")
    old_path = tmp_path / "old" / "state.json"
    payload = json.loads(old_result.stdout)
    assert old_result.returncode == 9
    assert payload["accion"] == "NONE"
    assert "estado v1 madre/hija retirado" in payload["motivo"]
    assert (
        hashlib.sha256(old_path.read_bytes()).hexdigest()
        == hashlib.sha256(json.dumps(old).encode("utf-8")).hexdigest()
    )
    new_dir = tmp_path / "new"
    cache["alvarovans"]["checked_at"] = now - 60
    new_result = _run_cli(new_dir, cache, None, "--guardar")
    assert new_result.returncode in {0, 10}
    assert (
        json.loads((new_dir / "state.json").read_text(encoding="utf-8"))["version"] == 2
    )


@pytest.mark.parametrize("kind", ["absent", "stale", "future", "bad_pct"])
def test_m07_cli_fail_closed(tmp_path, kind):
    """Before: la cache es ausente, vieja, futura o contiene un porcentaje inválido.

    During: ejecuta la CLI real sin guardar sobre una ruta de estado inexistente.
    After: devuelve rc9/NONE y no crea cache ausente ni estado en ningún caso.
    """
    now = 1000
    cache = (
        None
        if kind == "absent"
        else {
            "alvarovans": {
                "pct": 50,
                "weekly_pct": 20,
                "resets": 2000,
                "weekly_resets": 3000,
                "checked_at": (
                    now - 1500
                    if kind == "stale"
                    else now + 1500
                    if kind == "future"
                    else now - 60
                ),
            }
        }
    )
    if kind == "bad_pct":
        cache["alvarovans"]["pct"] = "no-num"
    result = _run_cli(tmp_path, cache, None)
    payload = json.loads(result.stdout)
    assert result.returncode == 9
    assert payload["accion"] == "NONE"
    if kind == "absent":
        assert not (tmp_path / "cache.json").exists()
    assert not (tmp_path / "state.json").exists()


def test_m08_cli_sin_guardar_no_escribe_y_con_guardar_escribe_atomico(tmp_path):
    """Before: existe estado v2 y la cache preferida es fresca.

    During: ejecuta una vez sin guardar y otra con --guardar sobre las mismas rutas.
    After: solo guardar cambia el estado, conserva lecturas y no deja temporales huérfanos.
    """
    now = time.time()
    cache = {
        "alvarovans": {
            "pct": 95,
            "weekly_pct": 20,
            "resets": now + 1000,
            "weekly_resets": now + 2000,
            "checked_at": now - 60,
        }
    }
    first = _run_cli(tmp_path, cache, state())
    state_path = tmp_path / "state.json"
    before = hashlib.sha256(state_path.read_bytes()).hexdigest()
    assert first.returncode == 0
    assert hashlib.sha256(state_path.read_bytes()).hexdigest() == before
    second = _run_cli(tmp_path, cache, None, "--guardar")
    assert second.returncode == 0
    assert hashlib.sha256(state_path.read_bytes()).hexdigest() != before
    assert json.loads(state_path.read_text(encoding="utf-8"))["lecturas"]
    assert sorted(path.name for path in tmp_path.iterdir()) == [
        "cache.json",
        "state.json",
    ]


@pytest.mark.parametrize(
    "field", ["pct", "weekly_pct", "refugio_pct", "refugio_weekly_pct"]
)
def test_r3m2_negativos_rechazados(tmp_path, field):
    """Before: una cuota medida de alvarovans o brabander es negativa.

    During: ejecuta la CLI con la única cuota envenenada y resets preferidos válidos.
    After: el lector fail-closed devuelve rc9 y acción NONE.
    """
    now = time.time()
    account = {
        "pct": 50,
        "weekly_pct": 20,
        "resets": now + 1000,
        "weekly_resets": now + 2000,
        "checked_at": now,
    }
    cache = {"alvarovans": account, "brabander": {"pct": 50, "weekly_pct": 20}}
    if field.startswith("refugio"):
        cache["brabander"]["weekly_pct" if field.endswith("weekly_pct") else "pct"] = -1
    else:
        account[field] = -200 if field == "pct" else -1
    result = _run_cli(tmp_path, cache, None)
    assert result.returncode == 9
    assert json.loads(result.stdout)["accion"] == "NONE"


def test_r3m2_envenenamiento_dos_ticks(tmp_path):
    """Before: el primer tick trae una cuota preferida negativa.

    During: guarda el tick envenenado y después reemplaza la cache por una sana.
    After: el primer tick no crea estado y el segundo termina en NONE con rc0.
    """
    now = time.time()
    state_path = tmp_path / "state.json"
    poisoned = {
        "alvarovans": {
            "pct": -200,
            "weekly_pct": 20,
            "resets": now + 1000,
            "weekly_resets": now + 2000,
            "checked_at": now - 150,
        }
    }
    first = _run_cli(tmp_path, poisoned, None, "--guardar")
    assert first.returncode == 9
    assert not state_path.exists()
    healthy = {
        "alvarovans": {
            "pct": 50,
            "weekly_pct": 20,
            "resets": now + 1000,
            "weekly_resets": now + 2000,
            "checked_at": now,
        }
    }
    second = _run_cli(tmp_path, healthy, None, "--guardar")
    assert second.returncode == 0
    assert json.loads(second.stdout)["accion"] == "NONE"


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), True, 1795132800000])
def test_r4m4_resets_invalidos_rc9(tmp_path, bad):
    """Before: el reset de cinco horas no es una medición admisible.

    During: invoca el CLI con NaN, infinito, booleano o epoch en milisegundos.
    After: rc9/NONE y ninguna ruta de estado creada.
    """
    now = time.time()
    cache = {
        "alvarovans": {
            "pct": 50,
            "weekly_pct": 20,
            "resets": bad,
            "weekly_resets": now + 1000,
            "checked_at": now,
        }
    }
    state_path = tmp_path / "state.json"
    result = _run_cli(tmp_path, cache, None, "--guardar")
    assert result.returncode == 9
    assert json.loads(result.stdout)["accion"] == "NONE"
    assert not state_path.exists()


def test_205c_deciding_account_stale_fails_closed(tmp_path):
    """Before: la tolerancia Fase C está activa pero brabander es vieja.

    During: reutiliza la cache v2 equivalente y el estado workers-en-refugio con wake futuro.
    After: la frescura de la cuenta decisora devuelve rc9 y NONE.
    """
    now = time.time()
    cache = _phase_c_cache(now)
    cache["brabander"]["checked_at"] = now - 1500
    result = _run_cli(tmp_path, cache, _phase_c_state(now + 3600))
    payload = json.loads(result.stdout)
    assert result.returncode == 9
    assert payload["accion"] == "NONE"


def test_205c_preferred_future_fails_closed(tmp_path):
    """Before: la cache preferida de Fase C está muy adelantada en el futuro.

    During: conserva brabander fresca y ejecuta la ruta CLI tolerante v2.
    After: el timestamp futuro falla cerrado con rc9 y NONE.
    """
    now = time.time()
    cache = _phase_c_cache(now)
    cache["alvarovans"]["checked_at"] = now + 999999
    result = _run_cli(tmp_path, cache, _phase_c_state(now + 3600))
    payload = json.loads(result.stdout)
    assert result.returncode == 9
    assert payload["accion"] == "NONE"


def test_m13_cli_propagates_window_into_persisted_decision_state(tmp_path):
    """Before: la cache CLI contiene una ventana escalar válida.

    During: ejecuta la lectura de cache y decisión por subprocess sin guardar.
    After: la identidad 5h aparece en la última lectura del estado emitido.
    """
    cache_path = _materialize_window_cache(tmp_path, "5h")
    state_path = _write_state(tmp_path, state())
    result = _run_cli_files(cache_path, state_path)
    payload = json.loads(result.stdout)
    assert result.returncode == 0
    assert payload["estado"]["lecturas"][-1]["ventana"] == "5h"


@pytest.mark.parametrize("bad_window", [[], {"id": "5h"}])
def test_m13_cli_invalid_window_fails_closed(tmp_path, bad_window):
    """Before: la cache lleva una identidad de ventana no escalar.

    During: ejecuta el lector de producción con cada forma inválida.
    After: devuelve rc9/NONE y nunca emite una acción de movimiento.
    """
    cache_path = _materialize_window_cache(tmp_path, bad_window)
    state_path = _write_state(tmp_path, state())
    result = _run_cli_files(cache_path, state_path)
    payload = json.loads(result.stdout)
    assert result.returncode == 9
    assert payload["accion"] == "NONE"
    assert not payload["accion"].startswith("MOVE_")


def test_m13_segundo_tick_persiste_identidad_de_ventana():
    """Before: el primer tick observa la ventana 5h y el segundo observa weekly.

    During: ejecuta dos decisiones consecutivas con historial persistido.
    After: conserva 5h en la lectura anterior y usa el suelo por incompatibilidad.
    """
    module = load_module()
    first = readings(50, now=700)
    first["ventana"] = "5h"
    persisted, _ = module.decide(first, state(), 700, [])
    second = readings(76, now=1000)
    second["ventana"] = "weekly"
    result, _ = module.decide(second, persisted, 1000, [])
    assert persisted["lecturas"][-1]["ventana"] == "5h"
    assert result["tasa_razon"] == "suelo-1pt-min"


def test_r5m2_cadencia_real():
    """Before: workers refugiados han superado su wake y conservan saldo.

    During: recorre retornos repetidos, confirmación y un wake perdido en v2.
    After: cada retorno es un único MOVE_WORKERS_PREFERIDA y la confirmación limpia el ciclo.
    """
    module = load_module()
    base = state(workers_en_refugio=True, agotada="5h", despertar_en=1000)
    first = module.decide(readings(80, 50, now=1000), base, 1000, [])
    second = module.decide(readings(80, 50, now=1300), first[0], 1300, [])
    third = module.decide(
        readings(80, 50, now=2140), second[0], 2140, ["workers_en_preferida"]
    )
    fourth = module.decide(readings(80, 50, now=3400), third[0], 3400, [])
    assert first[1]["tipo"] == "MOVE_WORKERS_PREFERIDA"
    assert second[1]["tipo"] == "MOVE_WORKERS_PREFERIDA"
    assert third[1]["tipo"] == "NONE" and fourth[1]["tipo"] == "NONE"
    missed = module.decide(readings(80, 50, now=1840), base, 1840, [])
    missed_next = module.decide(readings(80, 50, now=3400), missed[0], 3400, [])
    assert missed[1]["tipo"] == "MOVE_WORKERS_PREFERIDA"
    assert missed_next[1]["tipo"] == "MOVE_WORKERS_PREFERIDA"


def test_tasa_directa_cubre_suelo_parejas_y_ventanas_incompatibles():
    """Before: la proyección recibe historial y una lectura actual.

    During: prueba el suelo, una pareja positiva, una tasa no positiva y dos identidades incompatibles.
    After: solo una pareja temporal, numérica y de la misma ventana/reset se usa para calcular tasa.
    """
    module = load_module()
    current = {
        "checked_at": 1000,
        "pct": 76,
        "resets": 2000,
        "ventana": "5h",
    }
    assert module._tasa([], current) == (1.0, "suelo-1pt-min")
    rate, reason = module._tasa(
        [{"ts": 700, "pct": 50, "reset": 2000, "ventana": "5h"}], current
    )
    assert rate == pytest.approx(5.2)
    assert reason == "pareja-valida"
    assert module._tasa(
        [{"ts": 700, "pct": 76, "reset": 2000, "ventana": "5h"}], current
    ) == (0, "pareja-valida-tasa-no-positiva")
    assert module._tasa(
        [{"ts": 700, "pct": 50, "reset": 2000, "ventana": "5h"}],
        {**current, "ventana": "weekly"},
    ) == (1.0, "suelo-1pt-min")
    assert module._tasa(
        [{"ts": 700, "pct": 50, "reset": 2000, "ventana": "5h"}],
        {**current, "resets": 3000},
    ) == (1.0, "suelo-1pt-min")
    assert module._tasa(
        [{"ts": "no-numerico", "pct": 50, "reset": 2000, "ventana": "5h"}],
        current,
    ) == (1.0, "suelo-1pt-min")


def test_despertar_no_ejecutado_se_conserva_en_ticks_repetidos():
    """Before: el wake lleva más de diez minutos vencido y la cuota sigue alta.

    During: ejecuta dos ticks consecutivos sin cambiar la lectura ni registrar un reset.
    After: ambos ticks conservan DESPERTAR_NO_EJECUTADO y no inventan reintentos.
    """
    module = load_module()
    current = state(
        workers_en_refugio=True,
        agotada="5h",
        despertar_en=1000,
        reintentos=0,
    )
    current, action = module.decide(readings(90, 20, now=1001), current, 1001, [])
    assert action["tipo"] == "REINTENTAR_DESPERTAR"
    assert current["reintentos"] == 1
    for now in (1801, 1802):
        current, action = module.decide(readings(90, 20, now=now), current, now, [])
        assert action["tipo"] == "DESPERTAR_NO_EJECUTADO"
        assert current["reintentos"] == 1


def test_despertar_no_ejecutado_se_resuelve_con_cuota_baja():
    """Before: un wake vencido hace más de diez minutos dejó DNE con cuota alta.

    During: ejecuta el tick tardío que dispara DNE y un tick posterior con cuota menor de 85.
    After: la coordinadora resuelve el despertar con un único MOVE_WORKERS_PREFERIDA.
    """
    module = load_module()
    current = state(
        workers_en_refugio=True,
        agotada="5h",
        despertar_en=1000,
        reintentos=0,
    )
    current, retry = module.decide(readings(90, 20, now=1001), current, 1001, [])
    assert retry["tipo"] == "REINTENTAR_DESPERTAR"
    current, missed = module.decide(readings(90, 20, now=1801), current, 1801, [])
    assert missed["tipo"] == "DESPERTAR_NO_EJECUTADO"
    current, resolved = module.decide(readings(80, 20, now=1802), current, 1802, [])
    assert resolved["tipo"] == "MOVE_WORKERS_PREFERIDA"
    assert resolved["ejecutor"] == "coordinadora"
    assert resolved["reanudar_parados"] is True


def test_estado_nan_no_se_emite_en_payload_ni_guardado(tmp_path):
    """Before: el estado temporal contiene un NaN interno heredado de una escritura laxa.

    During: ejecuta la CLI con --guardar y parsea su payload con un parser que rechaza constantes NaN.
    After: la CLI devuelve rc9 sin emitir NaN ni reemplazar el fichero venenoso.
    """
    now = time.time()
    poisoned = state(lecturas=[{"ts": float("nan"), "pct": 50}])
    cache = {
        "alvarovans": {
            "pct": 50,
            "weekly_pct": 20,
            "resets": now + 1000,
            "weekly_resets": now + 2000,
            "checked_at": now,
        }
    }
    result = _run_cli(tmp_path, cache, poisoned, "--guardar")
    json.loads(
        result.stdout,
        parse_constant=lambda constant: (_ for _ in ()).throw(ValueError(constant)),
    )
    assert result.returncode == 9
    assert "NaN" not in result.stdout
    assert "NaN" in (tmp_path / "state.json").read_text(encoding="utf-8")
    assert not list(tmp_path.glob(".state.json.*.tmp"))


def test_cache_estado_y_roster_con_bom_se_leen(tmp_path):
    """Before: cache, estado y roster pueden llegar como UTF-8 con BOM.

    During: lee cache y estado por sus rutas de producción y calcula el hash del roster BOM.
    After: los tres artefactos se aceptan y el hash ignora solo el prefijo BOM.
    """
    module = load_module()
    now = time.time()
    cache_path = tmp_path / "cache.json"
    state_path = tmp_path / "state.json"
    roster_path = tmp_path / "roster.json"
    cache_path.write_bytes(
        b"\xef\xbb\xbf"
        + json.dumps(
            {
                "alvarovans": {
                    "pct": 40,
                    "weekly_pct": 20,
                    "resets": now + 1000,
                    "weekly_resets": now + 2000,
                    "checked_at": now,
                }
            }
        ).encode("utf-8")
    )
    state_path.write_bytes(b"\xef\xbb\xbf" + json.dumps(state()).encode("utf-8"))
    roster_path.write_bytes(b"\xef\xbb\xbf" + b'{"workers": 1}')
    readings_value = module._read_cache(cache_path, state(), now)
    assert readings_value["pct"] == 40
    assert module._read_state(state_path)["version"] == 2
    assert (
        module._roster_sha12(roster_path)
        == hashlib.sha256(b'{"workers": 1}').hexdigest()[:12]
    )


def test_flight_roster_path_precede_alias_cuando_ambos_existen(
    tmp_path, monkeypatch, capsys
):
    """Before: FLIGHT_ROSTER_PATH y FLIGHT_ROSTER señalan rosters distintos.

    During: guarda un ciclo con ambas variables y después con solo el alias de compatibilidad.
    After: la ruta explícita gana primero y el alias solo se usa como fallback.
    """
    module = load_module()
    now = time.time()
    cache_path = tmp_path / "cache.json"
    cache_path.write_text(
        json.dumps(
            {
                "alvarovans": {
                    "pct": 50,
                    "weekly_pct": 20,
                    "resets": now + 1000,
                    "weekly_resets": now + 2000,
                    "checked_at": now,
                }
            }
        ),
        encoding="utf-8",
    )
    roster_a = tmp_path / "a.json"
    roster_b = tmp_path / "b.json"
    roster_a.write_text("A", encoding="utf-8")
    roster_b.write_text("B", encoding="utf-8")
    monkeypatch.setenv("FLIGHT_ROSTER_PATH", str(roster_a))
    monkeypatch.setenv("FLIGHT_ROSTER", str(roster_b))
    state_a = tmp_path / "state-a.json"
    assert (
        module.main(["--cache", str(cache_path), "--estado", str(state_a), "--guardar"])
        == 0
    )
    capsys.readouterr()
    assert (
        json.loads(state_a.read_text(encoding="utf-8"))["roster_sha12"]
        == hashlib.sha256(b"A").hexdigest()[:12]
    )
    monkeypatch.delenv("FLIGHT_ROSTER_PATH")
    state_b = tmp_path / "state-b.json"
    assert (
        module.main(["--cache", str(cache_path), "--estado", str(state_b), "--guardar"])
        == 0
    )
    capsys.readouterr()
    assert (
        json.loads(state_b.read_text(encoding="utf-8"))["roster_sha12"]
        == hashlib.sha256(b"B").hexdigest()[:12]
    )


def test_checked_at_iso_sin_zona_falla_cerrado(tmp_path):
    """Before: checked_at es ISO pero carece de información de zona horaria.

    During: ejecuta el lector de cache por la ruta CLI con resets válidos.
    After: el guard devuelve rc9 y una acción NONE fail-closed.
    """
    now = time.time()
    cache = {
        "alvarovans": {
            "pct": 50,
            "weekly_pct": 20,
            "resets": now + 1000,
            "weekly_resets": now + 2000,
            "checked_at": datetime.now().isoformat(),
        }
    }
    result = _run_cli(tmp_path, cache, None)
    payload = json.loads(result.stdout)
    assert result.returncode == 9
    assert payload["accion"] == "NONE"
    assert "timestamp sin zona horaria" in payload["motivo"]


def test_cache_legacy_falla_cerrado_y_roster_se_conserva():
    """Before: las lecturas no numéricas y los rosters divergentes son inseguras.

    During: llama directamente a la decisión con ambos tipos de inconsistencia.
    After: la lectura mala no mueve y el roster divergente aborta con coordinadora.
    """
    module = load_module()
    result = module.decide(readings(pct="unknown"), state(), 1000, [])
    assert action_pair(result) == ("NONE", None)
    _, action = module.decide(
        readings(roster_sha12="new"), state(roster_sha12="old"), 1000, []
    )
    assert action["tipo"] == "ABORTAR_CICLO_Y_AVISAR"
    assert action["ejecutor"] == "coordinadora"


def test_m11_control_roster_igual_sigue_maquina():
    """Before: el estado y la lectura comparten una identidad de roster conocida.

    During: decide con roster igual y agotamiento preferido en el flujo v2 normal.
    After: no aborta por roster y solicita mover workers a brabander.
    """
    module = load_module()
    result = module.decide(
        readings(100, 20, roster_sha12="aaaa1111bbbb"),
        state(roster_sha12="aaaa1111bbbb"),
        1000,
        [],
    )
    assert result[1]["tipo"] == "MOVE_WORKERS_REFUGE_Y_PROGRAMAR_DESPERTAR"
    assert result[1]["tipo"] != "ABORTAR_CICLO_Y_AVISAR"
    assert result[1]["ejecutor"] == "coordinadora"


def test_revisor_im_events_keep_semantics():
    """Before: el ciclo v2 conserva los cinco defaults del revisor IM.

    During: procesa relevo, retorno y cambio de fase.
    After: mantiene cuenta, timestamps UTC y fase sin producir movimiento.
    """
    module = load_module()
    result, action = module.decide(
        readings(), state(), 1000, ["revisor_im_en_refugio", "revisor_im_fase_c"]
    )
    assert result["revisor_im_en_refugio"] is True
    assert result["revisor_im_cuenta"] == module.REFUGIO
    assert datetime.fromisoformat(result["revisor_im_relevo"]).timestamp() == 1000
    assert result["revisor_im_fase"] == "C"
    assert action["tipo"] == "NONE"


def test_revisor_im_account_events_record_without_new_action():
    """Before: el mismo estado v2 puede recibir un evento de cuenta del revisor IM.

    During: compara la acción base con las acciones tras refugio y preferida del revisor.
    After: ambos eventos registran estado sin introducir una acción nueva.
    """
    module = load_module()
    readings_value = readings(50, 20)
    base_action = action_pair(module.decide(readings_value, state(), 1000, []))
    refuge_action = action_pair(
        module.decide(
            readings_value,
            state(),
            1000,
            ["revisor_im_en_refugio"],
        )
    )
    preferred_action = action_pair(
        module.decide(
            readings_value,
            state(),
            1000,
            ["revisor_im_en_preferida"],
        )
    )
    assert refuge_action == base_action
    assert preferred_action == base_action


def test_revisor_im_unknown_event_cli_is_rejected():
    """Before: la CLI solo admite los eventos de fase IM declarados.

    During: entrega un evento de fase Z desconocido al parser real.
    After: argparse rechaza la invocación con exit code 2.
    """
    with pytest.raises(SystemExit) as caught:
        load_module().main(["--evento", "revisor_im_fase_z"])
    assert caught.value.code == 2


@pytest.mark.parametrize(
    ("event", "expected_phase"),
    [
        ("revisor_im_fase_a", "A"),
        ("revisor_im_fase_b", "B"),
        ("revisor_im_fase_c", "C"),
        ("revisor_im_fase_d", "D"),
    ],
)
def test_revisor_im_phase_events_record(event, expected_phase):
    """Before: el ciclo recibe cada evento de fase permitido del revisor IM.

    During: aplica A, B, C y D partiendo siempre del mismo estado v2.
    After: registra la fase correspondiente sin producir una acción nueva.
    """
    module = load_module()
    result, action = module.decide(readings(), state(), 1000, [event])
    assert result["revisor_im_fase"] == expected_phase
    assert action["tipo"] == "NONE"


def test_r3m5_checked_at_iso_aware_rc10(tmp_path):
    """Before: checked_at es ISO con zona horaria y la cuota está agotada.

    During: ejecuta la CLI real con una lectura UTC medible.
    After: no falla por timestamp y devuelve rc10 con movimiento a refugio.
    """
    now = time.time()
    cache = {
        "alvarovans": {
            "pct": 100,
            "weekly_pct": 20,
            "resets": now + 1000,
            "weekly_resets": now + 2000,
            "checked_at": datetime.now(tz=timezone.utc).isoformat(),
        }
    }
    result = _run_cli(tmp_path, cache, None)
    payload = json.loads(result.stdout)
    assert result.returncode == 10
    assert payload["accion"] == "MOVE_WORKERS_REFUGE_Y_PROGRAMAR_DESPERTAR"
