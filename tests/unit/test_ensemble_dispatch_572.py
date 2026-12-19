"""WOT-2026-572: asignaciones de credenciales etiquetadas en la capa 2."""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest


_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import ensemble_dispatch as ed  # noqa: E402


_REASON_LABEL = "asignacion a nombre de clave de credencial"
_D01_VALUE = "Ab3d-Ef90"
_D01_PAYLOAD = f"clave_maestra: {_D01_VALUE}"
_NEW_ASSIGNMENTS = [
    ("Credencial", ":", "'Cred-01a'"),
    ("credential", "=", "Credential-02"),
    ("CLAVE_SECRETA", ":", '"Secret-03"'),
    ("bearer", "=", "Bearer-04"),
    ("passwd", ":", "'Passwd-05'"),
    ("pwd", "=", "PwdValue-06"),
]
_LEGACY_ASSIGNMENTS = [
    'password = "Password-01"',
    'api_key = "ApiKey-02"',
    'token = "Token-03"',
    'secret = "Secret-04"',
]
_D07_CASES = [
    (_D01_PAYLOAD, _D01_VALUE),
    *[
        (f"{label}{separator}{value}", value.strip("'\""))
        for label, separator, value in _NEW_ASSIGNMENTS
    ],
    *[
        (payload, payload.split("=", 1)[1].strip().strip("'\""))
        for payload in _LEGACY_ASSIGNMENTS
    ],
]
_BENIGN_PAYLOADS = [
    "api_key and tokens are mentioned without an assignment",
    "la clave: es esto",
    "token = token.strip",
    "clave = ruta.name",
]
_OPACO = "kJ8vQz3XpR7mNw2LtY6bHc4FdA9sG1eU5iO0"


def _preflight(payload: str) -> tuple[bool, str]:
    return ed.privacy_preflight(payload, "public", {}, [])


def test_d01_clave_maestra_con_dos_puntos_y_valor_sin_comillas_se_bloquea():
    allowed, reason = _preflight(_D01_PAYLOAD)

    assert allowed is False
    assert ed._content_leak(_D01_PAYLOAD) == _REASON_LABEL
    assert _D01_VALUE not in reason


@pytest.mark.parametrize("label, separator, value", _NEW_ASSIGNMENTS)
def test_d02_vocabulario_ampliado_bloquea_valores_quoted_y_unquoted(
    label, separator, value
):
    payload = f"{label}{separator}{value}"

    allowed, reason = _preflight(payload)

    assert allowed is False
    assert ed._content_leak(payload) == _REASON_LABEL
    assert value.strip("'\"") not in reason


@pytest.mark.parametrize("payload", _LEGACY_ASSIGNMENTS)
def test_d03_asignaciones_legacy_siguen_bloqueadas(payload):
    allowed, reason = _preflight(payload)

    assert allowed is False
    assert _REASON_LABEL in reason


@pytest.mark.parametrize("payload", _BENIGN_PAYLOADS)
def test_d04_prosa_y_expresiones_de_codigo_no_muerden(payload):
    allowed, reason = _preflight(payload)

    assert allowed is True, reason
    assert ed._content_leak(payload) is None


@pytest.mark.parametrize(
    "payload",
    [
        "password = credential.strip",
        "token = callable_name(",
        "mytoken = Ab3d-Ef90",
    ],
)
def test_d04_no_acepta_identificadores_de_codigo_ni_prefijos_embebidos(payload):
    assert ed._content_leak(payload) is None


def test_d05_prosa_real_y_bundles_no_disparan_la_capa_2():
    root = Path(ed.__file__).resolve().parents[1]
    prose = list(root.glob("*.md")) + list((root / "prompts").glob("*.md"))
    fixtures = list((root / "tests" / "fixtures" / "ensemble_bundles").glob("*.md"))

    assert len(prose) >= 10
    assert len(fixtures) == 3

    paths = prose + fixtures
    hits = []
    for path in paths:
        try:
            payload = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        leak = ed._content_leak(payload)
        if leak is not None:
            hits.append((path.name, leak))

    assert hits == []


def test_d06_capa_2_es_ortogonal_a_entropia_y_mutacion_conserva_capa_3(
    monkeypatch,
):
    assert ed._entropy_leak(_D01_PAYLOAD) is None
    assert ed._entropy_leak(_OPACO) is not None

    old_pattern = re.compile(
        r"(password|api_key|token|secret)\s*=\s*[\"'][^\"']{8,}[\"']",
        re.IGNORECASE,
    )
    monkeypatch.setattr(ed, "_CREDENTIAL_ASSIGNMENT", old_pattern)

    allowed, _ = _preflight(_D01_PAYLOAD)
    assert allowed is True, "el mutante legacy debe perder d-01"
    for label, separator, value in _NEW_ASSIGNMENTS:
        allowed, _ = _preflight(f"{label}{separator}{value}")
        assert allowed is True, f"el mutante legacy debe perder {label}"
    for payload in _LEGACY_ASSIGNMENTS:
        allowed, _ = _preflight(payload)
        assert allowed is False, "la mutacion no debe romper la cobertura legacy"


@pytest.mark.parametrize("payload, value", _D07_CASES)
def test_d07_reason_no_fuga_el_valor_de_ninguna_asignacion(payload, value):
    allowed, reason = _preflight(payload)

    assert allowed is False
    assert value not in reason
    assert value not in (ed._content_leak(payload) or "")
