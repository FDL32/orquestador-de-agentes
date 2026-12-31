"""Pruebas del ayudante de espera por hechos."""

from __future__ import annotations

import subprocess
import sys

import pytest

import tests._espera as espera


class _Reloj:
    """Reloj de juguete que avanza solo con las pausas."""

    def __init__(self) -> None:
        """Before: no se ha observado ninguna pausa.
        During: inicializa el instante y el registro de pausas.
        After: el reloj queda listo para ser parcheado en el ayudante.
        """
        self.instante = 0.0
        self.pausas: list[float] = []

    def monotonic(self) -> float:
        """Before: el reloj tiene un instante actual.
        During: devuelve ese instante sin avanzar.
        After: la lectura no produce efectos secundarios.
        """
        return self.instante

    def sleep(self, segundos: float) -> None:
        """Before: el ayudante pide una pausa positiva.
        During: registra la pausa y adelanta el reloj.
        After: las esperas futuras observan el tiempo simulado.
        """
        self.pausas.append(segundos)
        if len(self.pausas) >= 100000:
            raise AssertionError("el reloj de juguete se ha quedado colgado")
        self.instante += segundos


class _Vivo:
    """Proceso de juguete con una secuencia controlada de estados."""

    def __init__(self, estados: list[int | None], returncode: int) -> None:
        """Before: se conocen los estados que debe devolver poll.
        During: guarda la secuencia y el rc final.
        After: el objeto puede probar la deteccion de muerte.
        """
        self.estados = iter(estados)
        self.returncode = returncode

    def poll(self) -> int | None:
        """Before: queda al menos una lectura de estado.
        During: consume la siguiente lectura.
        After: devuelve vivo o el rc configurado.
        """
        return next(self.estados)


def test_espera_hasta_ya_cierta_no_pausa(monkeypatch) -> None:
    """Before: la condicion ya es cierta y el tope es cero.
    During: ejecuta hasta con el reloj de juguete.
    After: termina sin pedir pausas.
    """
    reloj = _Reloj()
    monkeypatch.setattr(espera, "time", reloj)

    espera.hasta(lambda: True, tope=0)

    assert reloj.pausas == [], f"e-02 ya_cierta: pausas={reloj.pausas!r}"


def test_espera_hasta_mira_hasta_que_ocurre(monkeypatch) -> None:
    """Before: la condicion se vuelve cierta en la cuarta mirada.
    During: espera con pausas simuladas de 10 ms.
    After: termina tras tres pausas.
    """
    reloj = _Reloj()
    miradas = iter([False, False, False, True])
    monkeypatch.setattr(espera, "time", reloj)

    espera.hasta(lambda: next(miradas), tope=1)

    assert reloj.pausas == [0.01, 0.01, 0.01], f"e-02 ocurre: pausas={reloj.pausas!r}"


def test_espera_hasta_proceso_muerto_falla_enseguida(monkeypatch) -> None:
    """Before: la condicion no ocurre y el proceso muere en la tercera mirada.
    During: comprueba la muerte antes de seguir durmiendo.
    After: falla con el rc y un tiempo simulado menor que cinco segundos.
    """
    reloj = _Reloj()
    vivo = _Vivo([None, None, 7], 7)
    monkeypatch.setattr(espera, "time", reloj)

    with pytest.raises(AssertionError) as fallo:
        espera.hasta(lambda: False, vivo=vivo)

    assert "rc 7" in str(fallo.value), f"e-02 muerto: {fallo.value}"
    assert reloj.instante < 5, f"e-02 muerto: tardo {reloj.instante}"


def test_espera_hasta_muere_justo_al_cumplirse(monkeypatch) -> None:
    """Before: la condicion ocurre justo cuando el proceso ya ha muerto.
    During: vuelve a mirar la condicion tras poll.
    After: acepta el hecho y cuenta dos miradas.
    """
    reloj = _Reloj()
    miradas = 0
    vivo = _Vivo([7], 0)
    monkeypatch.setattr(espera, "time", reloj)

    def condicion() -> bool:
        """Before: la condicion aun puede ser falsa.
        During: cuenta la mirada actual y la vuelve cierta en la segunda.
        After: devuelve el resultado de esta mirada.
        """
        nonlocal miradas
        miradas += 1
        return miradas == 2

    espera.hasta(condicion, vivo=vivo)

    assert miradas == 2, f"e-02 justo: miradas={miradas}"


def test_espera_hasta_tope_vencido_falla(monkeypatch) -> None:
    """Before: la condicion nunca ocurre y no hay proceso vigilado.
    During: avanza el reloj de juguete hasta el tope por defecto.
    After: falla declarando el tope completo.
    """
    reloj = _Reloj()
    monkeypatch.setattr(espera, "time", reloj)

    with pytest.raises(AssertionError, match="no paso lo esperado en 300 s"):
        espera.hasta(lambda: False)

    assert reloj.instante >= 300, f"e-02 tope: {reloj.instante}"


def test_espera_vence_el_primer_wait_tras_la_senal(monkeypatch) -> None:
    """Before: la senal ocurre en la tercera mirada de un proceso lento.
    During: arma el corte antes de lanzar el proceso y llama a wait con tope.
    After: solo ese primer wait vence con el tope solicitado.
    """
    miradas = iter([False, False, True])
    topes = espera.vence_tras(monkeypatch, espera, lambda: next(miradas))
    proceso = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            proceso.wait(timeout=9)
        assert (topes, list(miradas)) == ([9], []), (
            f"e-02 primero: {(topes, list(miradas))!r}"
        )
    finally:
        proceso.kill()
        proceso.wait()


def test_espera_vence_segundo_proceso_es_real(monkeypatch) -> None:
    """Before: la senal ya es cierta y se lanzan dos procesos reales.
    During: espera solo al segundo proceso con un tope amplio.
    After: el segundo rc pasa sin corte y no se arma ningun tope.
    """
    topes = espera.vence_tras(monkeypatch, espera, lambda: True)
    primero = subprocess.Popen([sys.executable, "-c", "raise SystemExit(3)"])
    segundo = subprocess.Popen([sys.executable, "-c", "raise SystemExit(4)"])
    try:
        rc = segundo.wait(timeout=300)
        assert rc == 4, f"e-02 segundo proceso: rc={rc}"
        assert topes == [], f"e-02 segundo proceso: topes={topes!r}"
    finally:
        primero.wait()


def test_espera_vence_segundo_wait_es_real(monkeypatch) -> None:
    """Before: un proceso real sale con rc tres y la senal ya es cierta.
    During: el primer wait vence y el segundo wait conserva su semantica real.
    After: el segundo wait devuelve el rc y solo registra el primer tope.
    """
    topes = espera.vence_tras(monkeypatch, espera, lambda: True)
    proceso = subprocess.Popen([sys.executable, "-c", "raise SystemExit(3)"])
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            proceso.wait(timeout=9)
        rc = proceso.wait(timeout=300)
        assert rc == 3, f"e-02 segundo wait: rc={rc}"
        assert topes == [9], f"e-02 segundo wait: topes={topes!r}"
    finally:
        proceso.wait()


def test_espera_vence_wait_sin_tope_es_real(monkeypatch) -> None:
    """Before: un proceso real sale con rc tres y no se pide un tope.
    During: llama a wait sin argumento timeout.
    After: devuelve el rc y no registra ningun tope.
    """
    topes = espera.vence_tras(monkeypatch, espera, lambda: True)
    proceso = subprocess.Popen([sys.executable, "-c", "raise SystemExit(3)"])

    rc = proceso.wait()

    assert rc == 3, f"e-02 sin tope: rc={rc}"
    assert topes == [], f"e-02 sin tope: topes={topes!r}"


def test_espera_vence_hijo_muerto_sin_senal_falla(monkeypatch) -> None:
    """Before: la senal no ocurre y el hijo real termina con rc seis.
    During: espera el hecho vigilando la vida del hijo.
    After: falla enseguida con el rc del hijo muerto.
    """
    espera.vence_tras(monkeypatch, espera, lambda: False)
    proceso = subprocess.Popen([sys.executable, "-c", "raise SystemExit(6)"])
    try:
        with pytest.raises(AssertionError, match=r"rc 6"):
            proceso.wait(timeout=9)
    finally:
        proceso.wait()
