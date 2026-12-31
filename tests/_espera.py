"""Esperas de prueba a un hecho, no a un tiempo.

Before: una prueba depende de lo que haga otro proceso o hilo.
During: se mira el hecho cada 10 ms; el tope solo evita quedarse colgado.
After: se sigue en cuanto el hecho ocurre, o la prueba falla y dice por que.
"""

from __future__ import annotations

import subprocess
import time
from collections.abc import Callable
from typing import Any


TOPE_COLGADO_S = 300.0
PAUSA_S = 0.01


def hasta(
    condicion: Callable[[], object],
    *,
    vivo: Any = None,
    tope: float = TOPE_COLGADO_S,
) -> None:
    """Before: ``condicion`` sera cierta cuando ocurra el hecho esperado.
    During: la mira cada 10 ms, y mira si ``vivo`` (un proceso) sigue vivo.
    After: vuelve si se cumple; si ``vivo`` muere antes o vence ``tope``, falla.
    """
    fin = time.monotonic() + tope
    while not condicion():
        if vivo is not None and vivo.poll() is not None:
            if condicion():
                return
            raise AssertionError(
                f"el proceso acabo (rc {vivo.returncode}) sin que pasara lo esperado"
            )
        if time.monotonic() > fin:
            raise AssertionError(f"no paso lo esperado en {tope:g} s")
        time.sleep(PAUSA_S)


def vence_tras(monkeypatch: Any, modulo: Any, senal: Callable[[], object]) -> list:
    """Before: ``modulo`` lanza un proceso y lo corta con ``wait(timeout=...)``.
    During: ese primer ``wait`` con tope, del primer proceso, vence al darse ``senal``.
    After: lo demas es real; devuelve los topes pedidos en ese primer ``wait``.
    """
    real = subprocess.Popen
    nacidos: list[Any] = []
    topes: list[float] = []

    class PopenQueVence(real):  # type: ignore[misc, valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            nacidos.append(self)

        def wait(self, timeout: float | None = None) -> int:
            if timeout is not None and nacidos[0] is self and not topes:
                topes.append(timeout)
                hasta(senal, vivo=self)
                raise subprocess.TimeoutExpired(self.args, timeout)
            return super().wait(timeout)

    monkeypatch.setattr(modulo.subprocess, "Popen", PopenQueVence)
    return topes
