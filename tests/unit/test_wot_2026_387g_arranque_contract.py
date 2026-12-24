"""Pruebas del contrato de arranque de la plantilla de vuelo.

Before: la plantilla de arranque existe y contiene una cabecera de huecos.
During: se validan terminos prohibidos y huecos obligatorios en copias de texto.
After: la plantilla valida y las mutaciones invalidas fallan con el mensaje esperado.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.unit.test_vuelo_pilares_templates import parse_template


ARRANQUE_PATH = (
    Path(__file__).resolve().parents[2]
    / "prompts"
    / "vuelo_pilares_templates"
    / "ARRANQUE_PLANTILLA.md"
)
FORBIDDEN_TERMS = ("marker", "effort")
REQUIRED_HOLES = ("ID_SUPERVISORA", "HILO_SUPERVISORA")
HEADER_START = "<!-- Marcadores declarados: "
HEADER_END = "-->"


def _read_arranque() -> str:
    """Lee la plantilla de arranque.

    Before: la ruta de la plantilla esta definida.
    During: se lee el fichero como UTF-8.
    After: devuelve el texto completo de la plantilla.
    """
    return ARRANQUE_PATH.read_text(encoding="utf-8")


def _check_arranque(text: str) -> None:
    """Comprueba los terminos prohibidos y los huecos obligatorios.

    Before: ``text`` contiene una plantilla o una copia alterada.
    During: revisa terminos, parsea huecos y comprueba los obligatorios.
    After: termina sin resultado o lanza ``ValueError`` con la causa.
    """
    folded = text.casefold()
    for term in FORBIDDEN_TERMS:
        if term in folded:
            raise ValueError(f"termino prohibido: {term}")
    declared, _ = parse_template(text)
    for name in REQUIRED_HOLES:
        if name not in declared:
            raise ValueError(f"falta el hueco: {name}")


def _append_line(text: str, line: str) -> str:
    """Anade una linea al final de un texto.

    Before: ``text`` y ``line`` son cadenas de texto.
    During: concatena ambos con saltos de linea.
    After: devuelve el texto ampliado.
    """
    return f"{text}\n{line}\n"


def _add_hole(text: str, name: str) -> str:
    """Anade un hueco declarado y usado a una copia de la plantilla.

    Before: ``text`` contiene la cabecera declarativa.
    During: inserta el hueco en la primera cabecera y en el cuerpo.
    After: devuelve la copia alterada o lanza ``AssertionError``.
    """
    changed = text.replace(HEADER_START, f"{HEADER_START}<{name}> ", 1)
    if changed == text:
        raise AssertionError("la cabecera no cambia")
    return _append_line(changed, f"Prueba: {{{{{name}}}}}")


def _remove_hole(text: str, name: str) -> str:
    """Quita un hueco de la cabecera y de todas sus apariciones del cuerpo.

    Before: ``text`` contiene una declaracion y el cuerpo de una plantilla.
    During: separa cabecera y cuerpo y elimina el hueco solicitado.
    After: devuelve la copia sin el hueco o lanza ``AssertionError``.
    """
    header, end, body = text.partition(HEADER_END)
    if f"<{name}>" not in header or f"{{{{{name}}}}}" not in body:
        raise AssertionError(f"nada que quitar: {name}")
    return header.replace(f"<{name}>", "") + end + body.replace(f"{{{{{name}}}}}", "")


def test_387g_d01_real_template_passes() -> None:
    """La plantilla real valida el contrato de arranque."""
    _check_arranque(_read_arranque())


@pytest.mark.parametrize(
    ("added", "term"),
    [
        ("marker", "marker"),
        ("--marker", "marker"),
        ("effort", "effort"),
        ("MARKER", "marker"),
        ("--MARKER", "marker"),
        ("EFFORT", "effort"),
    ],
)
def test_387g_d02_forbidden_term_in_text_is_rejected(added: str, term: str) -> None:
    """Rechaza terminos prohibidos, incluidos los casos en mayusculas de d-03."""
    text = _append_line(_read_arranque(), f"Prueba: {added}")
    with pytest.raises(ValueError) as caught:
        _check_arranque(text)
    assert str(caught.value) == f"termino prohibido: {term}"


@pytest.mark.parametrize(
    ("name", "term"),
    [("EFFORT", "effort"), ("MARKER_HILO", "marker")],
)
def test_387g_d03_forbidden_hole_is_rejected(name: str, term: str) -> None:
    """Rechaza huecos declarados cuyo nombre contiene un termino prohibido."""
    text = _add_hole(_read_arranque(), name)
    with pytest.raises(ValueError) as caught:
        _check_arranque(text)
    assert str(caught.value) == f"termino prohibido: {term}"


def test_387g_d04_ctx_tick_is_allowed() -> None:
    """Permite una mencion adicional de ctx_tick."""
    _check_arranque(_append_line(_read_arranque(), "Prueba: ctx_tick"))


@pytest.mark.parametrize("name", ["ID_SUPERVISORA", "HILO_SUPERVISORA"])
def test_387g_d05_missing_required_hole_is_rejected(name: str) -> None:
    """Rechaza cada hueco obligatorio cuando se elimina de la copia."""
    text = _remove_hole(_read_arranque(), name)
    with pytest.raises(ValueError) as caught:
        _check_arranque(text)
    assert str(caught.value) == f"falta el hueco: {name}"


def test_387g_d06_new_legitimate_hole_passes() -> None:
    """Permite un hueco nuevo declarado y usado."""
    _check_arranque(_add_hole(_read_arranque(), "HUECO_NUEVO"))


@pytest.mark.parametrize(
    "text",
    [
        pytest.param(
            "<!-- Marcadores declarados: <OTRO> -->\n{{OTRO}}\n", id="ninguno"
        ),
        pytest.param(
            "<!-- Marcadores declarados: <AUSENTE> -->\n{{OTRO}}\n",
            id="solo_cabecera",
        ),
        pytest.param(
            "<!-- Marcadores declarados: <OTRO> -->\n{{AUSENTE}}\n",
            id="solo_cuerpo",
        ),
    ],
)
def test_387g_d08_removing_absent_hole_fails(text: str) -> None:
    """Falla al quitar un hueco ausente de la cabecera o del cuerpo."""
    with pytest.raises(AssertionError) as caught:
        _remove_hole(text, "AUSENTE")
    assert str(caught.value) == "nada que quitar: AUSENTE"


def test_387g_c05_forbidden_term_is_checked_before_header() -> None:
    """Comprueba el termino prohibido antes de exigir una cabecera."""
    text = "texto sin cabecera con effort\n"
    with pytest.raises(ValueError) as caught:
        _check_arranque(text)
    assert str(caught.value) == "termino prohibido: effort"
