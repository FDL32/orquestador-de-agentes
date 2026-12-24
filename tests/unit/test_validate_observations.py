#!/usr/bin/env python3
"""
Tests unitarios para scripts/validate_observations.py

Verifica que el validador rechace entradas invalidas y acepte entradas validas
segun el contrato en skills/_shared/ap-schema.md.
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest


# Importar el modulo bajo test
sys.path.insert(0, str(Path(__file__).parent.parent.parent / "scripts"))
from validate_observations import (
    validate_applies_to,
    validate_category,
    validate_confidence,
    validate_domain,
    validate_id_ref,
    validate_id_ref_array,
    validate_impact,
    validate_observation,
    validate_signal,
    validate_source,
    validate_source_ticket,
    validate_status,
    validate_surface,
    validate_timestamp,
    validate_topic,
)


class TestValidateTimestamp:
    """Tests para validacion de timestamp ISO-8601."""

    def test_valid_iso8601_with_z(self):
        """Timestamp valido con Z (UTC)."""
        assert validate_timestamp("2026-05-27T12:00:00Z") is None

    def test_valid_iso8601_with_offset(self):
        """Timestamp valido con offset de zona horaria."""
        assert validate_timestamp("2026-05-27T12:00:00+00:00") is None
        assert validate_timestamp("2026-05-27T07:00:00-05:00") is None

    def test_valid_iso8601_with_millis(self):
        """Timestamp valido con milisegundos."""
        assert validate_timestamp("2026-05-27T12:00:00.123Z") is None

    def test_invalid_not_string(self):
        """Timestamp no es string."""
        assert validate_timestamp(12345) is not None
        assert validate_timestamp(None) is not None

    def test_invalid_format(self):
        """Formato no ISO-8601."""
        assert validate_timestamp("2026-05-27 12:00:00") is not None
        assert validate_timestamp("05/27/2026") is not None

    def test_invalid_date(self):
        """Fecha invalida (no existe)."""
        assert validate_timestamp("2026-13-45T12:00:00Z") is not None


class TestValidateTopic:
    """Tests para validacion de topic (kebab-case)."""

    def test_valid_kebab_case(self):
        """Topic valido en kebab-case."""
        assert validate_topic("mi-patron") is None
        assert validate_topic("protocol-key-assumption") is None
        assert validate_topic("test123") is None

    def test_valid_single_word(self):
        """Topic valido de una palabra."""
        assert validate_topic("testing") is None
        assert validate_topic("a") is None

    def test_invalid_not_string(self):
        """Topic no es string."""
        assert validate_topic(123) is not None
        assert validate_topic(None) is not None

    def test_invalid_empty(self):
        """Topic vacio."""
        assert validate_topic("") is not None
        assert validate_topic("   ") is not None

    def test_invalid_uppercase(self):
        """Topic con mayusculas."""
        assert validate_topic("Mi-Patron") is not None
        assert validate_topic("TEST") is not None

    def test_invalid_underscore(self):
        """Topic con underscore (no kebab-case)."""
        assert validate_topic("mi_patron") is not None
        assert validate_topic("snake_case") is not None

    def test_invalid_starts_with_number(self):
        """Topic que empieza con numero."""
        assert validate_topic("123-test") is not None


class TestValidateSignal:
    """Tests para validacion de signal."""

    def test_valid_signal(self):
        """Signal valido."""
        assert validate_signal("Descripcion clara del problema") is None
        assert validate_signal("Que fallo exactamente y que regla se deriva") is None

    def test_invalid_not_string(self):
        """Signal no es string."""
        assert validate_signal(123) is not None
        assert validate_signal(None) is not None

    def test_invalid_empty(self):
        """Signal vacio."""
        assert validate_signal("") is not None
        assert validate_signal("   ") is not None


class TestValidateSource:
    """Tests para validacion de source."""

    def test_valid_source(self):
        """Source valido."""
        assert validate_source("human_audit_WP-2026-154") is None
        assert validate_source("session-2026-05-27") is None

    def test_invalid_not_string(self):
        """Source no es string."""
        assert validate_source(123) is not None
        assert validate_source(None) is not None

    def test_invalid_empty(self):
        """Source vacio."""
        assert validate_source("") is not None


class TestValidateAppliesTo:
    """Tests para validacion de applies_to (enum)."""

    def test_valid_values(self):
        """Valores validos de applies_to."""
        for value in ["code", "mixed", "docs", "all"]:
            assert validate_applies_to(value) is None, f"{value} deberia ser valido"

    def test_invalid_not_string(self):
        """applies_to no es string."""
        assert validate_applies_to(123) is not None
        assert validate_applies_to(None) is not None

    def test_invalid_value(self):
        """Valor no permitido."""
        assert validate_applies_to("python") is not None
        assert validate_applies_to("documentation") is not None  # debe ser "docs"


class TestValidateConfidence:
    """Tests para validacion de confidence (float 0.0-1.0)."""

    def test_valid_values(self):
        """Valores validos de confidence."""
        assert validate_confidence(0.0) is None
        assert validate_confidence(0.5) is None
        assert validate_confidence(0.95) is None
        assert validate_confidence(1.0) is None

    def test_valid_int(self):
        """Confidence como entero (0 o 1)."""
        assert validate_confidence(0) is None
        assert validate_confidence(1) is None

    def test_invalid_not_number(self):
        """Confidence no es numero."""
        assert validate_confidence("0.5") is not None
        assert validate_confidence(None) is not None

    def test_invalid_range(self):
        """Fuera de rango [0.0, 1.0]."""
        assert validate_confidence(-0.1) is not None
        assert validate_confidence(1.1) is not None
        assert validate_confidence(2.0) is not None


class TestValidateDomain:
    """Tests para validacion de domain (enum)."""

    def test_valid_values(self):
        """Valores validos de domain.

        esta lista estaba escrita a mano y llevaba tiempo
        DESINCRONIZADA -- enumeraba 7 de los 9 dominios (le faltaban
        `delivery-hygiene` y `builder-contract`), asi que pasaba en verde sin
        cubrir el enum real. Ahora se deriva de la fuente unica; la barrera
        estatica de tests/unit/test_observation_domains.py impide reintroducir
        una copia literal.
        """
        from bus.observation_domains import VALID_DOMAINS

        assert VALID_DOMAINS, "el enum no puede estar vacio"
        for value in VALID_DOMAINS:
            assert validate_domain(value) is None, f"{value} deberia ser valido"

    def test_invalid_not_string(self):
        """domain no es string."""
        assert validate_domain(123) is not None
        assert validate_domain(None) is not None

    def test_invalid_value(self):
        """Valor no permitido."""
        assert validate_domain("security") is not None  # debe ser "security-gates"
        assert validate_domain("unknown") is not None


class TestValidateImpact:
    """Tests para validacion de impact (opcional, low|medium|high)."""

    def test_valid_values(self):
        """Valores validos de impact."""
        for value in ["low", "medium", "high"]:
            assert validate_impact(value) is None, f"{value} deberia ser valido"

    def test_valid_none(self):
        """Impact None es valido (campo opcional)."""
        assert validate_impact(None) is None

    def test_invalid_not_string(self):
        """Impact no es string."""
        assert validate_impact(123) is not None
        assert validate_impact(True) is not None

    def test_invalid_value(self):
        """Valor no permitido."""
        assert validate_impact("critical") is not None
        assert validate_impact("") is not None


class TestValidateCategory:
    """Tests para validacion de category (legacy enum)."""

    def test_valid_values(self):
        """Valores validos de category."""
        for value in ["convention", "decision", "fact", "pattern"]:
            assert validate_category(value) is None, f"{value} deberia ser valido"

    def test_invalid_not_string(self):
        """Category no es string."""
        assert validate_category(123) is not None
        assert validate_category(None) is not None

    def test_invalid_value(self):
        """Valor no permitido."""
        assert validate_category("opinion") is not None
        assert validate_category("summary") is not None


class TestValidateSourceTicket:
    """Tests para validacion de source_ticket."""

    def test_valid_source_ticket(self):
        """Source ticket valido."""
        assert validate_source_ticket("WP-2026-177") is None
        assert validate_source_ticket("WP-TEST-001") is None

    def test_invalid_not_string(self):
        """Source ticket no es string."""
        assert validate_source_ticket(123) is not None
        assert validate_source_ticket(None) is not None

    def test_invalid_empty(self):
        """Source ticket vacio."""
        assert validate_source_ticket("") is not None
        assert validate_source_ticket("   ") is not None


class TestValidateSurface:
    """Tests para validacion de surface (opcional, array de strings)."""

    def test_valid_array(self):
        """Surface valido como array de strings."""
        assert validate_surface(["file.py", "test_file.py"]) is None
        assert validate_surface([]) is None  # array vacio es valido

    def test_valid_none(self):
        """Surface None es valido (campo opcional)."""
        assert validate_surface(None) is None

    def test_invalid_not_array(self):
        """Surface no es array."""
        assert validate_surface("file.py") is not None
        assert validate_surface(123) is not None

    def test_invalid_element(self):
        """Elemento no es string."""
        assert validate_surface(["file.py", 123]) is not None


class TestValidateStatus:
    """Tests para validacion de status (WOT-2026-045f: vigencia, opcional)."""

    def test_valid_values(self):
        """Los 4 valores del enum son validos."""
        for value in ("active", "refined", "refuted", "superseded"):
            assert validate_status(value) is None

    def test_valid_none(self):
        """status ausente (None) es valido -- equivale a 'active' por defecto."""
        assert validate_status(None) is None

    def test_invalid_not_string(self):
        """status no es string."""
        assert validate_status(123) is not None

    def test_invalid_value(self):
        """status fuera del enum."""
        assert validate_status("vigente") is not None


class TestValidateIdRef:
    """Tests para refuted_by/superseded_by (WOT-2026-045f: id simple, opcional)."""

    def test_valid_string(self):
        assert validate_id_ref("obs-abc123", "refuted_by") is None

    def test_valid_none(self):
        assert validate_id_ref(None, "refuted_by") is None

    def test_invalid_not_string(self):
        assert validate_id_ref(123, "refuted_by") is not None

    def test_invalid_empty(self):
        assert validate_id_ref("", "superseded_by") is not None


class TestValidateIdRefArray:
    """Tests para supersedes/refines/related (WOT-2026-045f: array de ids, opcional)."""

    def test_valid_array(self):
        assert validate_id_ref_array(["obs-a", "obs-b"], "supersedes") is None
        assert validate_id_ref_array([], "related") is None

    def test_valid_none(self):
        assert validate_id_ref_array(None, "refines") is None

    def test_invalid_not_array(self):
        assert validate_id_ref_array("obs-a", "supersedes") is not None

    def test_invalid_element_not_string(self):
        assert validate_id_ref_array(["obs-a", 123], "supersedes") is not None

    def test_invalid_element_empty_string(self):
        assert validate_id_ref_array(["obs-a", ""], "related") is not None

    def test_refutes_uses_the_same_id_shape_as_supersedes(self):
        """refutes acepta ids canonicos y rechaza ids con forma invalida."""
        assert validate_id_ref_array(["obs-a"], "refutes") is None
        assert validate_id_ref_array(["missing-prefix"], "refutes") is not None

    def test_legacy_relation_arrays_keep_non_obs_ids_valid(self):
        """Las relaciones legacy conservan la forma historica no vacia."""
        assert validate_id_ref_array(["WOT-2026-123a"], "supersedes") is None
        assert validate_id_ref_array(["WOT-2026-123a"], "related") is None

    @pytest.mark.parametrize("value", ["not-an-array", [123], ["obs-"]])
    def test_refutes_malformed_values_are_explicit_errors(self, value):
        """Las tres formas invalidas no pasan silenciosamente."""
        error = validate_id_ref_array(value, "refutes")
        assert error is not None
        assert "refutes" in error


def test_validate_observation_accepts_valid_refutes():
    """Una relacion refutes bien formada se acepta como supersedes."""
    record = {
        "timestamp": "2026-05-27T12:00:00Z",
        "topic": "mi-patron",
        "signal": "Descripcion del problema",
        "source": "manual",
        "applies_to": "code",
        "confidence": 0.95,
        "domain": "testing",
        "source_ticket": "WP-2026-177",
        "refutes": ["obs-antigua"],
    }
    assert validate_observation(record, line_num=1) == []


def test_validate_observation_rejects_malformed_refutes_end_to_end():
    """La ruta completa rechaza refutes con id de forma invalida."""
    record = {
        "timestamp": "2026-05-27T12:00:00Z",
        "topic": "mi-patron",
        "signal": "Descripcion del problema",
        "source": "manual",
        "applies_to": "code",
        "confidence": 0.95,
        "domain": "testing",
        "source_ticket": "WP-2026-177",
        "refutes": ["missing-prefix"],
    }

    errors = validate_observation(record, line_num=1)

    assert errors
    assert any("refutes" in error for error in errors)


def test_refutes_documentation_is_canonical_and_prompt_is_pointer():
    """La documentacion canonica existe y memory_upload no duplica el schema."""
    root = Path(__file__).parents[2]
    schema = (root / "skills" / "_shared" / "ap-schema.md").read_text(encoding="utf-8")
    prompt = (root / "prompts" / "memory_upload.md").read_text(encoding="utf-8")
    assert "`supersedes` / `refutes` / `refines` / `related`" in schema
    assert "canonical `refutes` relation" in prompt
    assert prompt.count("canonical `refutes` relation") == 1


def test_strict_dangling_relation_is_error_with_resolvable_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Con una admision pareada, una referencia ausente es ERROR."""
    import validate_observations

    destination = tmp_path / "destination"
    (destination / ".agent").mkdir(parents=True)
    monkeypatch.setattr(
        validate_observations, "resolve_paired_destination", lambda _: destination
    )
    path = tmp_path / "observations.jsonl"
    path.write_text(
        json.dumps(
            {
                "id": "obs-new",
                "timestamp": "2026-05-27T12:00:00Z",
                "topic": "mi-patron",
                "signal": "Descripcion del problema",
                "source": "manual",
                "applies_to": "code",
                "confidence": 0.95,
                "domain": "testing",
                "source_ticket": "WP-2026-177",
                "refutes": ["obs-missing"],
            }
        )
        + "\n",
        encoding="utf-8",
    )

    success, errors = validate_observations.validate_file(path, strict=True)
    assert not success
    assert any(
        "obs-missing" in error and "universo" in error.lower() for error in errors
    )


def test_strict_dangling_relation_without_admission_is_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Sin admision resoluble, el colgante degrada a warning y no a ERROR."""
    import validate_observations

    monkeypatch.setattr(
        validate_observations, "resolve_paired_destination", lambda _: None
    )
    path = tmp_path / "observations.jsonl"
    path.write_text(
        json.dumps(
            {
                "id": "obs-new",
                "timestamp": "2026-05-27T12:00:00Z",
                "topic": "mi-patron",
                "signal": "Descripcion del problema",
                "source": "manual",
                "applies_to": "code",
                "confidence": 0.95,
                "domain": "testing",
                "source_ticket": "WP-2026-177",
                "supersedes": ["obs-missing"],
            }
        )
        + "\n",
        encoding="utf-8",
    )

    with pytest.warns(UserWarning, match="colgante"):
        success, errors = validate_observations.validate_file(path, strict=True)
    assert success
    assert errors == []


def test_strict_dangling_relation_outside_motor_uses_paired_admission(
    monkeypatch: pytest.MonkeyPatch,
):
    """Un archivo fuera del motor usa el destino pareado para admitir ERROR."""
    import validate_observations

    with tempfile.TemporaryDirectory(prefix="memory-retirement-admission-") as raw_root:
        external_root = Path(raw_root)
        destination = external_root / "destination"
        (destination / ".agent").mkdir(parents=True)
        monkeypatch.setattr(
            validate_observations,
            "resolve_paired_destination",
            lambda _: destination,
        )
        path = external_root / "observations.jsonl"
        path.write_text(
            json.dumps(
                {
                    "id": "obs-new",
                    "timestamp": "2026-05-27T12:00:00Z",
                    "topic": "mi-patron",
                    "signal": "Descripcion del problema",
                    "source": "manual",
                    "applies_to": "code",
                    "confidence": 0.95,
                    "domain": "testing",
                    "source_ticket": "WP-2026-177",
                    "supersedes": ["obs-missing"],
                }
            )
            + "\n",
            encoding="utf-8",
        )

        success, errors = validate_observations.validate_file(path, strict=True)
    assert not success
    assert any(
        "obs-missing" in error and "universo" in error.lower() for error in errors
    )


def test_strict_rejects_relation_that_closes_cycle(tmp_path: Path):
    """strict rechaza el alta que cierra un ciclo de retirada."""
    import validate_observations

    path = tmp_path / "observations.jsonl"
    records = [
        {
            "id": "obs-a",
            "timestamp": "2026-05-27T12:00:00Z",
            "topic": "a",
            "signal": "A",
            "source": "manual",
            "applies_to": "code",
            "confidence": 0.95,
            "domain": "testing",
            "source_ticket": "WP-2026-177",
            "supersedes": ["obs-b"],
        },
        {
            "id": "obs-b",
            "timestamp": "2026-05-28T12:00:00Z",
            "topic": "b",
            "signal": "B",
            "source": "manual",
            "applies_to": "code",
            "confidence": 0.95,
            "domain": "testing",
            "source_ticket": "WP-2026-177",
            "refutes": ["obs-a"],
        },
    ]
    path.write_text(
        "".join(json.dumps(record) + "\n" for record in records), encoding="utf-8"
    )

    success, errors = validate_observations.validate_file(path, strict=True)
    assert not success
    assert any("ciclo" in error.lower() for error in errors)


def _record_127w(suffix: str, **relations: Any) -> dict[str, Any]:
    """Crear un record valido para los casos de WOT-2026-127w."""
    return {
        "id": f"obs-127w-{suffix}",
        "timestamp": "2026-11-27T12:00:00Z",
        "topic": "mi-patron",
        "signal": f"Leccion {suffix}",
        "source": "manual",
        "applies_to": "code",
        "confidence": 0.95,
        "domain": "testing",
        "source_ticket": "WP-2026-177",
        **relations,
    }


def _write_root_127w(
    tmp_path: Path, files: dict[str, list[dict[str, Any] | str]]
) -> Path:
    """Escribir los ficheros de memoria de una raiz temporal 127w."""
    memory_root = tmp_path / "raiz" / ".agent" / "runtime" / "memory"
    for relative_path, lines in files.items():
        path = memory_root / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        content = "\n".join(
            line if isinstance(line, str) else json.dumps(line) for line in lines
        )
        if lines:
            content += "\n"
        path.write_text(content, encoding="utf-8")
    return memory_root


def _pair_127w(monkeypatch: pytest.MonkeyPatch, paired: Path | None) -> None:
    """Fijar el par 127w en los dos modulos que cargan el universo."""
    import validate_observations
    from bus import memory_retirement

    monkeypatch.setattr(
        validate_observations, "resolve_paired_destination", lambda _: paired
    )
    monkeypatch.setattr(
        memory_retirement, "resolve_paired_destination", lambda _: paired
    )


_W01_CASES_127W = (
    (
        {
            "archive/observations.2026-11.jsonl": [_record_127w("a")],
            "archive/observations.2026-12.jsonl": [
                _record_127w("b", supersedes=["obs-127w-a"])
            ],
        },
        "archive/observations.2026-12.jsonl",
    ),
    (
        {
            "archive/observations.2026-11.jsonl": [_record_127w("a")],
            "archive/observations.2026-12.jsonl": [
                _record_127w("b", refutes=["obs-127w-a"])
            ],
        },
        "archive/observations.2026-12.jsonl",
    ),
    (
        {
            "archive/observations.2026-11.jsonl": [
                _record_127w("a", superseded_by="obs-127w-b")
            ],
            "archive/observations.2026-12.jsonl": [_record_127w("b")],
        },
        "archive/observations.2026-11.jsonl",
    ),
)

_W02_CASES_127W = (
    (
        {
            "archive/observations.2026-11.jsonl": [_record_127w("a")],
            "observations.jsonl": [_record_127w("b", supersedes=["obs-127w-a"])],
        },
        "observations.jsonl",
    ),
    (
        {
            "observations.jsonl": [_record_127w("a")],
            "archive/observations.2026-12.jsonl": [
                _record_127w("b", supersedes=["obs-127w-a"])
            ],
        },
        "archive/observations.2026-12.jsonl",
    ),
)

_W03_CASE_127W = (
    {
        "archive/observations.2026-11.jsonl": [_record_127w("a")],
        "archive/observations.2026-12.jsonl": [
            _record_127w("x", supersedes=["obs-127w-no-existe"])
        ],
    },
    "archive/observations.2026-12.jsonl",
)

_W04_CASE_127W = (
    {
        "archive/observations.2026-11.jsonl": [
            _record_127w("a", supersedes=["obs-127w-b"])
        ],
        "archive/observations.2026-12.jsonl": [
            _record_127w("b", supersedes=["obs-127w-a"])
        ],
    },
    "archive/observations.2026-12.jsonl",
)

_W05_CASE_127W = (
    {
        "archive/observations.2026-11.jsonl": [
            _record_127w("a"),
            "{roto",
        ],
        "archive/observations.2026-12.jsonl": [
            _record_127w("b", supersedes=["obs-127w-a"])
        ],
    },
    "archive/observations.2026-12.jsonl",
)

_W06_CASES_127W = (
    (
        {
            "archive/observations.2026-11.jsonl": ["{roto"],
            "archive/observations.2026-12.jsonl": [_record_127w("b")],
        },
        "archive/observations.2026-12.jsonl",
    ),
    (
        {
            "archive/observations.2026-11.jsonl": ["{roto"],
            "archive/observations.2026-12.jsonl": [
                _record_127w("a"),
                _record_127w("b", supersedes=["obs-127w-a"]),
            ],
        },
        "archive/observations.2026-12.jsonl",
    ),
)

_W07_CASE_127W = (
    {
        "archive/observations.2026-11.jsonl": [_record_127w("a")],
        "archive/observations.2026-12.jsonl": [
            _record_127w("b", supersedes=["obs-127w-a"])
        ],
        "observations.jsonl": [_record_127w("x", supersedes=["obs-127w-no-existe"])],
    },
    "archive/observations.2026-12.jsonl",
)

_W08_CASES_127W = (
    *_W01_CASES_127W,
    *_W02_CASES_127W,
    _W03_CASE_127W,
    _W04_CASE_127W,
    _W05_CASE_127W,
    _W07_CASE_127W,
)


@pytest.mark.parametrize(
    "files, target",
    _W01_CASES_127W,
    ids=["w-01-supersedes", "w-01-refutes", "w-01-superseded-by"],
)
def test_validate_127w_w01_cross_month_relations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    files: dict[str, list[dict[str, Any] | str]],
    target: str,
):
    """w-01 valida relaciones entre meses del mismo destino."""
    import validate_observations

    paired = tmp_path / "par"
    (paired / ".agent").mkdir(parents=True)
    _pair_127w(monkeypatch, paired)
    memory_root = _write_root_127w(tmp_path, files)

    success, errors = validate_observations.validate_file(
        memory_root / target, strict=True
    )

    assert success
    assert errors == []


@pytest.mark.parametrize(
    "files, target",
    _W02_CASES_127W,
    ids=["w-02-l1-to-november", "w-02-december-to-l1"],
)
def test_validate_127w_w02_cross_buffer_archive_relations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    files: dict[str, list[dict[str, Any] | str]],
    target: str,
):
    """w-02 valida relaciones entre buffer L1 y archive."""
    import validate_observations

    paired = tmp_path / "par"
    (paired / ".agent").mkdir(parents=True)
    _pair_127w(monkeypatch, paired)
    memory_root = _write_root_127w(tmp_path, files)

    success, errors = validate_observations.validate_file(
        memory_root / target, strict=True
    )

    assert success
    assert errors == []


def test_validate_127w_w03_keeps_unknown_relation_dangling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """w-03 conserva como error una relacion sin objetivo en la raiz."""
    import validate_observations

    paired = tmp_path / "par"
    (paired / ".agent").mkdir(parents=True)
    _pair_127w(monkeypatch, paired)
    memory_root = _write_root_127w(tmp_path, _W03_CASE_127W[0])

    success, errors = validate_observations.validate_file(
        memory_root / _W03_CASE_127W[1], strict=True
    )

    assert not success
    assert len(errors) == 1
    assert "relacion colgante ausente del universo" in errors[0]
    assert "obs-127w-no-existe" in errors[0]


def test_validate_127w_w04_rejects_cross_month_cycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """w-04 rechaza un ciclo de retirada entre dos meses."""
    import validate_observations

    paired = tmp_path / "par"
    (paired / ".agent").mkdir(parents=True)
    _pair_127w(monkeypatch, paired)
    memory_root = _write_root_127w(tmp_path, _W04_CASE_127W[0])

    success, errors = validate_observations.validate_file(
        memory_root / _W04_CASE_127W[1], strict=True
    )

    assert not success
    assert len(errors) == 1
    assert errors[0].startswith("ciclo de retirada: ")
    assert "obs-127w-a, obs-127w-b" in errors[0]


def test_validate_127w_w05_rejects_unreadable_memory_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """w-05 rechaza un JSON roto en otro mes de la raiz."""
    import validate_observations

    paired = tmp_path / "par"
    (paired / ".agent").mkdir(parents=True)
    _pair_127w(monkeypatch, paired)
    memory_root = _write_root_127w(tmp_path, _W05_CASE_127W[0])

    success, errors = validate_observations.validate_file(
        memory_root / _W05_CASE_127W[1], strict=True
    )

    assert not success
    assert len(errors) == 1
    assert "no se pudo cargar el universo de memoria" in errors[0]
    assert "observations.2026-11.jsonl:2" in errors[0]


@pytest.mark.parametrize(
    "files, target",
    _W06_CASES_127W,
    ids=["w-06-broken-november", "w-06-broken-november-with-relation"],
)
def test_validate_127w_w06_ignores_root_when_first_pass_has_no_dangling(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    files: dict[str, list[dict[str, Any] | str]],
    target: str,
):
    """w-06 no lee la raiz si la primera pasada no deja colgantes."""
    import validate_observations

    paired = tmp_path / "par"
    (paired / ".agent").mkdir(parents=True)
    _pair_127w(monkeypatch, paired)
    memory_root = _write_root_127w(tmp_path, files)

    success, errors = validate_observations.validate_file(
        memory_root / target, strict=True
    )

    assert success
    assert errors == []


def test_validate_127w_w07_ignores_unrelated_l1_dangling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """w-07 no deja que un colgante ajeno del buffer tumbe el archivo."""
    import validate_observations

    paired = tmp_path / "par"
    (paired / ".agent").mkdir(parents=True)
    _pair_127w(monkeypatch, paired)
    memory_root = _write_root_127w(tmp_path, _W07_CASE_127W[0])

    success, errors = validate_observations.validate_file(
        memory_root / _W07_CASE_127W[1], strict=True
    )

    assert success
    assert errors == []


def test_validate_127w_w07_ignores_unrelated_dangling_with_ciclo_in_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Un colgante ajeno no cuenta como ciclo porque su id contenga esa palabra."""
    import validate_observations

    paired = tmp_path / "par"
    (paired / ".agent").mkdir(parents=True)
    _pair_127w(monkeypatch, paired)
    files = {
        "archive/observations.2026-11.jsonl": [_record_127w("a")],
        "archive/observations.2026-12.jsonl": [
            _record_127w("b", supersedes=["obs-127w-a"])
        ],
        "observations.jsonl": [
            _record_127w("ciclo-ajeno", supersedes=["obs-127w-no-existe"])
        ],
    }
    memory_root = _write_root_127w(tmp_path, files)

    success, errors = validate_observations.validate_file(
        memory_root / "archive/observations.2026-12.jsonl", strict=True
    )

    assert success
    assert errors == []


@pytest.mark.parametrize(
    "files, target",
    _W08_CASES_127W,
    ids=[
        "w-08-w01-supersedes",
        "w-08-w01-refutes",
        "w-08-w01-superseded-by",
        "w-08-w02-l1-to-november",
        "w-08-w02-december-to-l1",
        "w-08-w03",
        "w-08-w04",
        "w-08-w05",
        "w-08-w07",
    ],
)
def test_validate_127w_w08_without_pair_warns_and_accepts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    files: dict[str, list[dict[str, Any] | str]],
    target: str,
):
    """w-08 sin par degrada los montajes compartidos a warning."""
    import validate_observations

    _pair_127w(monkeypatch, None)
    memory_root = _write_root_127w(tmp_path, files)

    with pytest.warns(UserWarning, match="sin admision resoluble"):
        success, errors = validate_observations.validate_file(
            memory_root / target, strict=True
        )

    assert success
    assert errors == []


@pytest.mark.parametrize(
    "files, target",
    _W06_CASES_127W,
    ids=["w-08-bis-broken-november", "w-08-bis-broken-november-with-relation"],
)
def test_validate_127w_w08_bis_without_pair_has_no_warning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    files: dict[str, list[dict[str, Any] | str]],
    target: str,
):
    """w-08 bis sin par no avisa cuando no hay relacion colgante."""
    import warnings

    import validate_observations

    _pair_127w(monkeypatch, None)
    memory_root = _write_root_127w(tmp_path, files)

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        success, errors = validate_observations.validate_file(
            memory_root / target, strict=True
        )

    assert success
    assert errors == []


class TestValidateObservation:
    """Tests para validacion de una observacion completa."""

    def create_valid_record(self, **overrides: Any) -> dict[str, Any]:
        """Crear un record valido con overrides opcionales."""
        record = {
            "timestamp": "2026-05-27T12:00:00Z",
            "topic": "mi-patron",
            "signal": "Descripcion del problema",
            "source": "human_audit_WP-2026-154",
            "applies_to": "code",
            "confidence": 0.95,
            "domain": "testing",
            "source_ticket": "WP-2026-177",
        }
        record.update(overrides)
        return record

    def test_valid_minimal_record(self):
        """Record valido con campos minimos requeridos."""
        record = self.create_valid_record()
        errors = validate_observation(record, line_num=1)
        assert len(errors) == 0

    def test_valid_with_optional_fields(self):
        """Record valido con campos opcionales."""
        record = self.create_valid_record(surface=["file.py"], anti_pattern_id="AP-09")
        errors = validate_observation(record, line_num=1)
        assert len(errors) == 0

    def test_ap_style_record_requires_anti_pattern_id(self):
        """Un hallazgo ya marcado como AP debe llevar anti_pattern_id."""
        record = self.create_valid_record(signal="AP-09: fallo de contrato")
        record.pop("anti_pattern_id", None)
        errors = validate_observation(record, line_num=1)
        assert len(errors) == 1
        assert "anti_pattern_id" in errors[0]

    def test_unknown_anti_pattern_id_is_rejected(self):
        """anti_pattern_id debe existir en anti-patterns.md."""
        record = self.create_valid_record(
            signal="AP-09: fallo de contrato",
            anti_pattern_id="AP-99",
        )
        errors = validate_observation(record, line_num=1)
        assert len(errors) == 1
        assert "no existe en skills/_shared/anti-patterns.md" in errors[0]

    def test_missing_required_field(self):
        """Falta un campo obligatorio."""
        for field in [
            "timestamp",
            "topic",
            "signal",
            "source",
            "applies_to",
            "confidence",
            "domain",
            "source_ticket",
        ]:
            record = self.create_valid_record()
            del record[field]
            errors = validate_observation(record, line_num=1)
            assert len(errors) == 1
            assert f"falta campo obligatorio '{field}'" in errors[0]

    def test_invalid_field_value(self):
        """Valor invalido en campo valido."""
        record = self.create_valid_record(confidence=1.5)
        errors = validate_observation(record, line_num=1)
        assert len(errors) == 1
        assert "confidence" in errors[0]

    def test_multiple_errors(self):
        """Multiples errores en un record."""
        record = {
            "timestamp": "invalido",
            "topic": "INVALIDO",
            "signal": "",
            "source": "test",
            "applies_to": "wrong",
            "confidence": 2.0,
            "domain": "unknown",
        }
        errors = validate_observation(record, line_num=5)
        assert len(errors) >= 5  # Al menos 5 campos invalidos

    def test_legacy_entry_valid_in_strict(self):
        """Entrada legacy con category pasa validacion strict."""
        record = {
            "timestamp": "2026-05-27T12:00:00Z",
            "topic": "ticket-completion",
            "signal": "Descripcion del problema con suficiente longitud",
            "source": "session-close",
            "category": "fact",
            "source_ticket": "WP-2026-177",
        }
        errors = validate_observation(record, line_num=1)
        assert len(errors) == 0

    def test_canonical_entry_with_impact_valid(self):
        """Entrada canonica con impact pasa validacion."""
        record = {
            "timestamp": "2026-05-27T12:00:00Z",
            "topic": "mi-patron",
            "signal": "Descripcion del problema",
            "source": "human_audit_WP-2026-154",
            "domain": "delivery-hygiene",
            "confidence": 0.9,
            "applies_to": "code",
            "impact": "high",
            "source_ticket": "WP-2026-177",
        }
        errors = validate_observation(record, line_num=1)
        assert len(errors) == 0

    def test_canonical_entry_invalid_impact(self):
        """Impact invalido en entrada canonica."""
        record = {
            "timestamp": "2026-05-27T12:00:00Z",
            "topic": "mi-patron",
            "signal": "Descripcion del problema",
            "source": "test",
            "domain": "testing",
            "confidence": 0.9,
            "applies_to": "code",
            "impact": "critical",
            "source_ticket": "WP-2026-177",
        }
        errors = validate_observation(record, line_num=1)
        assert len(errors) == 1
        assert "impact" in errors[0]

    def test_canonical_entry_without_status_valid(self):
        """WOT-2026-045f: entrada SIN status (como las ~185 existentes) sigue
        valida -- la ausencia nunca es error, es el default implicito 'active'.
        """
        record = {
            "timestamp": "2026-05-27T12:00:00Z",
            "topic": "mi-patron",
            "signal": "Descripcion del problema",
            "source": "human_audit_WP-2026-154",
            "domain": "delivery-hygiene",
            "confidence": 0.9,
            "applies_to": "code",
            "source_ticket": "WP-2026-177",
        }
        errors = validate_observation(record, line_num=1)
        assert len(errors) == 0

    def test_canonical_entry_with_status_and_relations_valid(self):
        """WOT-2026-045f: entrada con status + relaciones nuevas pasa validacion."""
        record = {
            "timestamp": "2026-05-27T12:00:00Z",
            "topic": "mi-patron-refinado",
            "signal": "Correccion de un hallazgo anterior",
            "source": "human_audit_WP-2026-200",
            "domain": "delivery-hygiene",
            "confidence": 0.9,
            "applies_to": "code",
            "source_ticket": "WP-2026-200",
            "status": "active",
            "supersedes": ["obs-vieja1"],
            "refines": ["obs-vieja2"],
            "related": [],
        }
        errors = validate_observation(record, line_num=1)
        assert len(errors) == 0

    def test_canonical_entry_invalid_status(self):
        """WOT-2026-045f: status fuera del enum es rechazado."""
        record = {
            "timestamp": "2026-05-27T12:00:00Z",
            "topic": "mi-patron",
            "signal": "Descripcion del problema",
            "source": "test",
            "domain": "testing",
            "confidence": 0.9,
            "applies_to": "code",
            "source_ticket": "WP-2026-177",
            "status": "vigente",
        }
        errors = validate_observation(record, line_num=1)
        assert len(errors) == 1
        assert "status" in errors[0]

    def test_canonical_entry_refuted_with_refuted_by_valid(self):
        """WOT-2026-045f: entrada refutada con referencia a la que la refuta."""
        record = {
            "timestamp": "2026-05-27T12:00:00Z",
            "topic": "mi-patron-viejo",
            "signal": "Resulto ser falso",
            "source": "test",
            "domain": "testing",
            "confidence": 0.9,
            "applies_to": "code",
            "source_ticket": "WP-2026-177",
            "status": "refuted",
            "refuted_by": "obs-nueva1",
        }
        errors = validate_observation(record, line_num=1)
        assert len(errors) == 0

    def test_legacy_entry_invalid_category(self):
        """Category invalida en entrada legacy."""
        record = {
            "timestamp": "2026-05-27T12:00:00Z",
            "topic": "test",
            "signal": "Descripcion del problema con suficiente longitud",
            "source": "session-close",
            "category": "invalid",
            "source_ticket": "WP-2026-177",
        }
        errors = validate_observation(record, line_num=1)
        assert len(errors) == 1
        assert "category" in errors[0]

    def test_legacy_entry_missing_source_ticket(self):
        """Entrada legacy sin source_ticket falla."""
        record = {
            "timestamp": "2026-05-27T12:00:00Z",
            "topic": "test",
            "signal": "Descripcion del problema con suficiente longitud",
            "source": "session-close",
            "category": "fact",
        }
        errors = validate_observation(record, line_num=1)
        assert len(errors) == 1
        assert "source_ticket" in errors[0]

    @staticmethod
    def _canonical_record(**overrides):
        record = {
            "timestamp": "2026-05-27T12:00:00Z",
            "topic": "mi-patron",
            "signal": "Descripcion del problema",
            "source": "test",
            "domain": "testing",
            "confidence": 0.9,
            "applies_to": "code",
            "source_ticket": "WP-2026-177",
        }
        record.update(overrides)
        return record

    def test_canonical_entry_missing_domain_confidence_applies_to(self):
        """Entrada canonica sin domain/confidence/applies_to falla."""
        for field in ["domain", "confidence", "applies_to", "source_ticket"]:
            record = self._canonical_record()
            # Remove a canonical field to force legacy detection if needed
            del record[field]
            # If we removed the field that signals "canonical", it should still fail
            if field == "domain":
                errors = validate_observation(record, line_num=1)
                assert len(errors) >= 1
                assert any(
                    f"falta campo obligatorio '{field}'" in e or "Debe tener" in e
                    for e in errors
                )

    def test_builder_contract_domain_valid(self):
        """Dominio builder-contract es valido."""
        record = self._canonical_record(domain="builder-contract")
        errors = validate_observation(record, line_num=1)
        assert len(errors) == 0

    def test_delivery_hygiene_domain_valid(self):
        """Dominio delivery-hygiene es valido."""
        record = self._canonical_record(domain="delivery-hygiene")
        errors = validate_observation(record, line_num=1)
        assert len(errors) == 0


class TestIntegration:
    """Tests de integracion con archivo temporal."""

    def test_validate_valid_jsonl(self, tmp_path: Path):
        """Validar archivo JSONL con entradas validas."""
        observations_path = tmp_path / "observations.jsonl"

        valid_entries = [
            {
                "timestamp": "2026-05-27T12:00:00Z",
                "topic": "test-valid",
                "signal": "Test signal",
                "source": "test",
                "applies_to": "code",
                "confidence": 0.95,
                "domain": "testing",
                "source_ticket": "WP-2026-177",
            },
            {
                "timestamp": "2026-05-27T13:00:00Z",
                "topic": "another-test",
                "signal": "Another signal",
                "source": "test",
                "applies_to": "all",
                "confidence": 1.0,
                "domain": "security-gates",
                "surface": ["file.py"],
                "anti_pattern_id": "AP-01",
                "source_ticket": "WP-2026-177",
            },
        ]

        content = "\n".join(json.dumps(entry) for entry in valid_entries)
        observations_path.write_text(content, encoding="utf-8")

        from validate_observations import validate_file

        success, errors = validate_file(observations_path)

        assert success is True
        assert len(errors) == 0

    def test_validate_invalid_jsonl(self, tmp_path: Path):
        """Validar archivo JSONL con entradas invalidas."""
        observations_path = tmp_path / "observations.jsonl"

        invalid_entries = [
            {"timestamp": "invalido", "topic": "test"},  # Campos faltantes
            "no es un objeto",  # No es dict
        ]

        content = "\n".join(
            entry if isinstance(entry, str) else json.dumps(entry)
            for entry in invalid_entries
        )
        observations_path.write_text(content, encoding="utf-8")

        from validate_observations import validate_file

        success, errors = validate_file(observations_path)

        assert success is False
        assert len(errors) > 0

    def test_validate_empty_file(self, tmp_path: Path):
        """Validar archivo vacio."""
        observations_path = tmp_path / "observations.jsonl"
        observations_path.write_text("", encoding="utf-8")

        from validate_observations import validate_file

        success, errors = validate_file(observations_path)

        assert success is True
        assert len(errors) == 0

    def test_validate_nonexistent_file(self, tmp_path: Path):
        """Validar archivo que no existe."""
        observations_path = tmp_path / "does_not_exist.jsonl"

        from validate_observations import validate_file

        success, errors = validate_file(observations_path)

        assert success is True
        assert len(errors) == 1
        assert "no existe" in errors[0].lower()


class TestWOT2026013oContractDomains:
    """WOT-2026-013o: the strict validator rejects non-enum domains and the
    corrupt applies_to pattern with NO silent fallback. This guards the contract
    decision: collaboration/test-performance are not silently accepted; they
    must be migrated to canonical domains.
    """

    def test_non_enum_domains_are_rejected(self):
        # collaboration / test-performance are NOT canonical -> must be rejected.
        assert validate_domain("collaboration") is not None
        assert validate_domain("test-performance") is not None

    def test_canonical_targets_are_accepted(self):
        # The migration targets ARE canonical.
        assert validate_domain("delivery-hygiene") is None
        assert validate_domain("bus-architecture") is None
        assert validate_domain("testing") is None

    def test_applies_to_rejects_domain_value(self):
        # A domain value in applies_to (the corruption pattern) must be rejected.
        assert validate_applies_to("review-quality") is not None
        assert validate_applies_to("planning") is not None
        # Canonical applies_to values pass.
        for v in ("code", "mixed", "docs", "all"):
            assert validate_applies_to(v) is None


# =============================================================================
# WOT-2026-047f: the default target must not be a structural red.
#
# Measured 2026-08-02 (motor 4d65156) and re-measured 2026-08-08: with
# --strict and no --file the CLI validates the GITIGNORED BUFFER, where hooks
# dump tool-call telemetry, and returns "Validacion FALLIDA: 3100 error(es)".
# The TRACKED ARCHIVE validates clean. There is NO schema drift in portable
# memory: there is a LESSON validator pointed at a file that mixes telemetry
# with lessons, and telemetry does not meet the lesson schema NOR SHOULD IT.
#
# Why it is not cosmetic: a close session ran it without --file, read the red
# and reported "the motor has schema drift in its memory" -- a FALSE diagnosis
# that would have opened a migration ticket for a non-existent problem.
#
# Fix chosen (of the three the ticket allows): filter by PROVENANCE reusing
# is_hook_telemetry from bus/portable_memory_archive.py, which already
# discriminates by SHAPE and not by label. Filtering by `topic` alone would
# mask forever any legitimate lesson using that topic -- turning a false
# POSITIVE (noise) into a false NEGATIVE (a lesson lost in silence), and the
# risk asymmetry runs the other way.
# =============================================================================

_TELEMETRY = {
    "timestamp": "2026-07-28T07:46:40.133489+00:00",
    "topic": "tool_usage",
    "signal": "Tool view_file called",
    "source": "post_tool_hook",
    "tool": "view_file",
    "context": "Read file unknown, 0 lines",
    "session_id": "deb74bfd-13d7-45e7-996d-831c9f4489ab",
    "call_count": 0,
}

_LESSON = {
    "timestamp": "2026-08-02T10:00:00+00:00",
    "topic": "lesson",
    "signal": "un guard que nadie invoca es una norma, no una barrera",
    "source": "manual",
    "domain": "testing",
    "confidence": 0.9,
    "applies_to": "code",
    "source_ticket": "WOT-2026-047f",
    "id": "obs-guard-wiring",
}


def _write_jsonl(path: Path, records: list[dict[str, Any]]) -> Path:
    path.write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records),
        encoding="utf-8",
    )
    return path


def test_047f_telemetry_is_not_reported_as_schema_error(tmp_path: Path) -> None:
    """(2) A buffer mixing telemetry + one real lesson must not report the
    telemetry entries as schema errors.

    Telemetry legitimately lacks domain/confidence/applies_to/source_ticket;
    it is not a lesson and was never meant to be one.
    """
    from validate_observations import validate_file

    path = _write_jsonl(tmp_path / "observations.jsonl", [_TELEMETRY] * 5 + [_LESSON])
    success, errors = validate_file(path, strict=True)
    assert success, (
        "telemetry must be skipped by provenance, not flagged as broken "
        f"lessons (errors={errors[:3]})"
    )
    assert not errors


def test_047f_a_real_broken_lesson_is_still_caught(tmp_path: Path) -> None:
    """(3-MUTATION) The filter must NOT become a blanket pass.

    A genuine lesson with an invalid domain must still fail, proving we
    skipped telemetry rather than switching validation off.
    """
    from validate_observations import validate_file

    broken = dict(_LESSON, domain="not-a-canonical-domain")
    path = _write_jsonl(tmp_path / "observations.jsonl", [_TELEMETRY, broken])
    success, errors = validate_file(path, strict=True)
    assert not success, "a real lesson with a bad domain must still be rejected"
    assert any("domain" in e for e in errors)


def test_047f_telemetry_shaped_but_identified_is_still_a_lesson(
    tmp_path: Path,
) -> None:
    """Provenance, not label: a record carrying source=post_tool_hook AND
    topic=tool_usage but WITH an id/source_ticket is a hand-written lesson and
    must still be validated. This is the false-negative the ticket warns about.
    """
    from validate_observations import validate_file

    promoted = dict(
        _TELEMETRY, id="obs-promoted", source_ticket="WOT-2026-047f", domain="bogus"
    )
    path = _write_jsonl(tmp_path / "observations.jsonl", [promoted])
    success, errors = validate_file(path, strict=True)
    assert not success, (
        "a record with identity is a LESSON even if it looks like telemetry; "
        "filtering by topic alone would hide it forever"
    )
    assert any("domain" in e for e in errors)


def test_047f_archive_still_validates_strictly(tmp_path: Path) -> None:
    """(3) --file <archive> keeps validating exactly as today.

    The real barrier must not be loosened: the archive holds lessons only, so
    a broken one there must still fail.
    """
    from validate_observations import validate_file

    archive = _write_jsonl(
        tmp_path / "observations.2026-08.jsonl",
        [_LESSON, dict(_LESSON, id="obs-2", confidence=99.0)],
    )
    success, errors = validate_file(archive, strict=True)
    assert not success, "confidence out of [0,1] must still be rejected"
    assert any("confidence" in e for e in errors)


def test_067p_duplicate_applies_to_key_is_rejected(tmp_path: Path) -> None:
    """WOT-2026-067p: a line with a repeated JSON key (e.g. applies_to
    written twice) must FAIL validation, not silently keep the last value.

    json.loads's default dict construction accepts duplicate keys and keeps
    only the last one -- RFC 8259 leaves this undefined, and the old
    behavior let a corrupted entry validate as if nothing was wrong.
    """
    from validate_observations import validate_file

    # Hand-written raw JSON line with "applies_to" appearing TWICE -- cannot
    # be produced via a Python dict (dicts cannot hold duplicate keys), so
    # this bypasses _write_jsonl/_LESSON and writes the raw text directly.
    duplicated_line = (
        '{"timestamp": "2026-08-02T10:00:00+00:00", "topic": "lesson", '
        '"signal": "test duplicate key", "source": "manual", '
        '"domain": "testing", "confidence": 0.9, '
        '"applies_to": "code", "applies_to": "all", '
        '"source_ticket": "WOT-2026-067p"}\n'
    )
    path = tmp_path / "observations.jsonl"
    path.write_text(duplicated_line, encoding="utf-8")

    success, errors = validate_file(path, strict=True)
    assert not success, "a line with a duplicated JSON key must fail validation"
    assert any("duplicada" in e and "applies_to" in e for e in errors), (
        f"expected a duplicate-key error naming applies_to, got: {errors}"
    )


def test_067p_canonical_entry_without_duplicates_still_valid(
    tmp_path: Path,
) -> None:
    """WOT-2026-067p (b), control positivo: an entry with NO duplicate keys
    must keep validating exactly as before the object_pairs_hook change."""
    from validate_observations import validate_file

    path = _write_jsonl(tmp_path / "observations.jsonl", [_LESSON])
    success, errors = validate_file(path, strict=True)
    assert success, f"a canonical entry without duplicates must still pass: {errors}"


def test_066r_error_output_names_the_audited_path(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WOT-2026-066r: when validation fails, stderr must name the ABSOLUTE
    path that was actually audited -- without it, an agent running this
    from a destino's root cannot tell whether the motor's buffer or the
    destino's buffer was audited, producing a false drift diagnosis.
    """
    import sys as sys_module

    from validate_observations import main

    broken_path = tmp_path / "broken_observations.jsonl"
    broken_path.write_text(
        '{"timestamp": "2026-08-02T10:00:00+00:00", "topic": "lesson", '
        '"signal": "x", "source": "manual", "domain": "not-canonical", '
        '"confidence": 0.9, "applies_to": "code", '
        '"source_ticket": "WOT-2026-066r"}\n',
        encoding="utf-8",
    )

    monkeypatch.setattr(
        sys_module,
        "argv",
        ["validate_observations.py", "--strict", "--file", str(broken_path)],
    )

    exit_code = main()
    captured = capsys.readouterr()

    assert exit_code == 1
    assert str(broken_path.resolve()) in captured.err, (
        f"stderr must name the absolute audited path, got: {captured.err}"
    )


def test_066r_success_path_unaffected(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WOT-2026-066r control negativo: the SUCCESS branch (no errors) is
    out of scope for this ticket and must keep its existing message
    format unchanged."""
    import sys as sys_module

    from validate_observations import main

    good_path = _write_jsonl(tmp_path / "good_observations.jsonl", [_LESSON])

    monkeypatch.setattr(
        sys_module,
        "argv",
        ["validate_observations.py", "--strict", "--file", str(good_path)],
    )

    exit_code = main()
    captured = capsys.readouterr()

    assert exit_code == 0
    assert "Validacion EXITOSA" in captured.out


# =============================================================================
# WOT-2026-127e: --strict bare sin --file y L1 ausente -> SKIP: rc 0
# =============================================================================


def test_127e_strict_bare_without_file_and_l1_absent_returns_0_with_skip(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--strict sin --file y L1 ausente -> "SKIP:" linea + rc 0.

    Fija que en un motor code-only sin L1 el validador no falla (rc 0),
    imprime una linea que empieza con "SKIP:" explicando que no hay L1,
    y no produce el mensaje de "Validacion FALLIDA".

    Aisla la variable que lee (__file__ -> default path) para que el
    test sea hermetico: si el checkout REAL tiene .agent/runtime/memory/
    observations.jsonl, la suite no cae espuria (WOT-2026-047f, medido
    2026-08-02: 3 worktrees hermanos ya tenian el buffer vivo).
    """
    import sys as sys_module

    import validate_observations
    from validate_observations import main

    # Aislar el default del lector: Path(__file__).parent.parent cae en
    # tmp_path, asi que observations.jsonl esta ausente por construccion.
    monkeypatch.setattr(
        validate_observations,
        "__file__",
        str(tmp_path / "scripts" / "validate_observations.py"),
    )
    monkeypatch.setattr(
        sys_module,
        "argv",
        ["validate_observations.py", "--strict"],
    )

    exit_code = main()
    captured = capsys.readouterr()

    assert exit_code == 0, f"expected rc 0, got {exit_code}"
    assert "SKIP:" in captured.out, f'expected "SKIP:" in stdout, got: {captured.out}'
    assert "L1" in captured.out, "SKIP line should mention L1"


def test_127e_strict_bare_with_l1_present_in_isolated_path_does_not_skip(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Control negativo: con L1 PRESENTE en la ruta aislada, NO imprime SKIP.

    Fija que el test no pasa por un artefacto de ruta: si el L1 existe
    bajo el __file__ aislado, el validador continua y valida (no SKIP).
    """
    import sys as sys_module

    import validate_observations
    from validate_observations import main

    monkeypatch.setattr(
        validate_observations,
        "__file__",
        str(tmp_path / "scripts" / "validate_observations.py"),
    )

    # Crear L1 en la ruta aislada (tmp_path/.agent/runtime/memory/observations.jsonl)
    mem_dir = tmp_path / ".agent" / "runtime" / "memory"
    mem_dir.mkdir(parents=True)
    (mem_dir / "observations.jsonl").write_text(
        json.dumps(
            {
                "timestamp": "2026-08-02T10:00:00+00:00",
                "topic": "lesson",
                "signal": "x",
                "source": "manual",
                "domain": "testing",
                "confidence": 0.9,
                "applies_to": "code",
                "source_ticket": "WOT-2026-127e",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(
        sys_module,
        "argv",
        ["validate_observations.py", "--strict"],
    )

    exit_code = main()
    captured = capsys.readouterr()

    assert exit_code == 0, f"expected rc 0, got {exit_code}"
    assert "SKIP:" not in captured.out, (
        "con L1 presente no debe imprimir SKIP, got: " + captured.out
    )


def test_127e_strict_with_nonexistent_file_still_errors(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--strict --file <inexistente> -> rc != 0 (el guard de --file no es SKIP).

    Fija que el caso de SKIP solo aplica cuando se invoca BARE (sin --file)
    y el L1 default esta ausente: si se pasa --file explicitamente y el
    fichero no existe, sigue siendo error (rc != 0).
    """
    import sys as sys_module

    from validate_observations import main

    fake_path = tmp_path / "does_not_exist_observations.jsonl"

    monkeypatch.setattr(
        sys_module,
        "argv",
        ["validate_observations.py", "--strict", "--file", str(fake_path)],
    )

    exit_code = main()
    captured = capsys.readouterr()

    assert exit_code != 0, (
        f"expected non-zero rc for --file with missing file, got {exit_code}"
    )
    assert "SKIP:" not in captured.out, (
        "--file inexistente no debe producir SKIP, debe fallar"
    )
