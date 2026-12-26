"""Direct contract tests for the own-script detector.

Before: each test creates only a temporary operations and flight tree.
During: the detector is supplied with a synthetic activity index.
After: lines, return codes, and role state are verified without launching work.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import os
import time
from pathlib import Path

import pytest
from scripts.flight import guiones_propios as gp


_REAL_INDEX = gp.indice_actividades


def _world(
    root: Path, monkeypatch, programs: str = "scripts/flight/inventa_cosa.py"
) -> tuple[Path, Path]:
    """Create a minimal synthetic operations and flight tree."""
    ops = root / "ops"
    flight = root / "flight"
    design = flight / "diseno" / "co901"
    ops.mkdir(parents=True)
    design.mkdir(parents=True)
    (flight / "flight_roster.json").write_text(
        json.dumps(
            {
                "active_roles": {
                    "orquestador": {
                        "since": "2020-01-01T00:00:00+00:00",
                        "threadId": "synthetic-thread",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        gp,
        "indice_actividades",
        lambda _root: {
            "A-01": {
                "nombre": "actividad uno",
                "programa": programs,
                "dueno": "activity.md:1",
            }
        },
    )
    return ops, flight


def _write(path: Path, text: str) -> None:
    """Write a synthetic script with stable UTF-8 bytes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def test_231y_y07_actividad(tmp_path: Path, monkeypatch) -> None:
    """y07: real activity anchors drive the toy motor index."""
    ops, flight = _world(tmp_path, monkeypatch)
    motor = tmp_path / "motor"
    docs = motor / ".agent" / "rules" / "common"
    docs.mkdir(parents=True)
    (docs / "activity.md").write_text(
        "<"
        + "!-- ACTIVIDAD: A-41 | actividad de juguete | TIPIFICADA | dueno=aqui | "
        + "programa=scripts/flight/inventa_cosa.py | control=ninguno | deuda=ninguna -->\n"
        + "procedimiento\n",
        encoding="utf-8",
    )
    _write(motor / "scripts" / "flight" / "inventa_cosa.py", "synthetic\n")
    monkeypatch.setattr(gp, "indice_actividades", _REAL_INDEX)
    _write(ops / "a.sh", "inventa_cosa.py\n")
    _write(flight / "diseno" / "co901" / "sub" / "hondo" / "b.py", "inventa_cosa.py\n")
    _write(ops / "sub" / "c.sh", "inventa_cosa.py\n")
    _write(flight / "diseno" / "co9x" / "d.sh", "inventa_cosa.py\n")
    _write(flight / "diseno" / "im7" / "e.sh", "inventa_cosa.py\n")
    lines, rc = gp.revisa("coordinadora", ops, flight, motor, 2000)
    assert lines == [
        "AVISO guion-propio A-41 actividad de juguete: diseno/co901/sub/hondo/b.py, ops/a.sh | manda .agent/rules/common/activity.md:2",
        "guiones propios: 2 nuevos, 0 ya avisados",
    ]
    assert rc == 1


def test_231y_y07_nombre_entero(tmp_path: Path, monkeypatch) -> None:
    """y07-nombre-entero: embedded names do not match."""
    ops, flight = _world(tmp_path, monkeypatch)
    _write(ops / "a.sh", "otra_inventa_cosa.py\n")
    _write(ops / "b.sh", "C:/x/inventa_cosa.py\n")
    lines, rc = gp.revisa("coordinadora", ops, flight, tmp_path, 2000)
    assert (
        lines
        == [
            "AVISO guion-propio A-01 actividad uno: ops/b.sh | manda activity.md:1",
            "guiones propios: 1 nuevos, 0 ya avisados",
        ]
        and rc == 1
    )


@pytest.mark.parametrize("broken", (False, True))
def test_231y_y07_utf16(tmp_path: Path, monkeypatch, broken: bool) -> None:
    """y07-utf16: marked UTF-16 scripts, including odd bytes, are searchable."""
    ops, flight = _world(tmp_path, monkeypatch)
    path = ops / "a.ps1"
    raw = "inventa_cosa.py\n".encode("utf-16")
    path.write_bytes(raw + (b"\xff" if broken else b""))
    lines, rc = gp.revisa("coordinadora", ops, flight, tmp_path, 2000)
    assert (
        lines
        == [
            "AVISO guion-propio A-01 actividad uno: ops/a.ps1 | manda activity.md:1",
            "guiones propios: 1 nuevos, 0 ya avisados",
        ]
        and rc == 1
    )


def test_231y_y07_dos_actividades(tmp_path: Path, monkeypatch) -> None:
    """y07-dos-actividades: one script produces one notice per activity."""
    ops, flight = _world(tmp_path, monkeypatch)
    monkeypatch.setattr(
        gp,
        "indice_actividades",
        lambda _root: {
            "A-02": {
                "nombre": "dos",
                "programa": "scripts/flight/inventa_cosa.py",
                "dueno": "b:2",
            },
            "A-01": {
                "nombre": "uno",
                "programa": "scripts/flight/inventa_cosa.py",
                "dueno": "a:1",
            },
        },
    )
    _write(ops / "a.sh", "inventa_cosa.py\n")
    lines, rc = gp.revisa("coordinadora", ops, flight, tmp_path, 2000)
    assert (
        lines
        == [
            "AVISO guion-propio A-01 uno: ops/a.sh | manda a:1",
            "AVISO guion-propio A-02 dos: ops/a.sh | manda b:2",
            "guiones propios: 1 nuevos, 0 ya avisados",
        ]
        and rc == 1
    )


@pytest.mark.parametrize(
    ("since_offset", "last_offset", "expected"),
    (
        (3600, 7200, 0),
        (3600, -3600, 1),
        (-3600, 3600, 1),
        (3600, None, 0),
        (-3600, None, 1),
        (-3600, "null", 1),
        (3600, "null", 0),
    ),
)
def test_231y_y08_corte(
    tmp_path: Path, monkeypatch, since_offset: int, last_offset, expected: int
) -> None:
    """y08-corte: the minimum cutoff governs visibility."""
    ops, flight = _world(tmp_path, monkeypatch)
    _write(ops / "a.sh", "inventa_cosa.py\n")
    base = time.time()
    since = base + since_offset
    roster = json.loads((flight / "flight_roster.json").read_text(encoding="utf-8"))
    roster["active_roles"]["orquestador"]["since"] = dt.datetime.fromtimestamp(
        since, dt.timezone.utc
    ).isoformat()
    (flight / "flight_roster.json").write_text(json.dumps(roster), encoding="utf-8")
    if last_offset is not None:
        value = None if last_offset == "null" else base + last_offset
        (ops / "guiones_propios_vistos_coordinadora.json").write_text(
            json.dumps({"version": 1, "ultima_mirada": value, "huellas": {}}),
            encoding="utf-8",
        )
    assert gp.revisa("coordinadora", ops, flight, tmp_path, base)[1] == expected


def test_231y_y10_dos_ticks(tmp_path: Path, monkeypatch) -> None:
    """y10-dos-ticks: equal hashes are acknowledged."""
    ops, flight = _world(tmp_path, monkeypatch)
    path = ops / "a.sh"
    _write(path, "inventa_cosa.py\n")
    first, rc_first = gp.revisa("coordinadora", ops, flight, tmp_path, 2000)
    second, rc_second = gp.revisa("coordinadora", ops, flight, tmp_path, 2001)
    assert rc_first == 1 and rc_second == 0
    assert (
        first
        == [
            "AVISO guion-propio A-01 actividad uno: ops/a.sh | manda activity.md:1",
            "guiones propios: 1 nuevos, 0 ya avisados",
        ]
        and rc_first == 1
    )
    assert second == ["guiones propios: 0 nuevos, 1 ya avisados"] and rc_second == 0


def test_231y_y10_cambia(tmp_path: Path, monkeypatch) -> None:
    """y10-cambia: changed bytes alert again."""
    ops, flight = _world(tmp_path, monkeypatch)
    path = ops / "a.sh"
    _write(path, "inventa_cosa.py\n")
    gp.revisa("coordinadora", ops, flight, tmp_path, 2000)
    _write(path, "inventa_cosa.py\nchanged\n")
    lines, rc = gp.revisa("coordinadora", ops, flight, tmp_path, 2002)
    assert (
        lines
        == [
            "AVISO guion-propio A-01 actividad uno: ops/a.sh | manda activity.md:1",
            "guiones propios: 1 nuevos, 0 ya avisados",
        ]
        and rc == 1
    )


def test_231y_y10_puestos(tmp_path: Path, monkeypatch) -> None:
    """y10-puestos: states are independent by role."""
    ops, flight = _world(tmp_path, monkeypatch)
    path = ops / "a.sh"
    _write(path, "inventa_cosa.py\n")
    gp.revisa("coordinadora", ops, flight, tmp_path, 2000)
    lines, rc = gp.revisa("supervisora", ops, flight, tmp_path, 2001)
    assert (
        lines
        == [
            "AVISO guion-propio A-01 actividad uno: ops/a.sh | manda activity.md:1",
            "guiones propios: 1 nuevos, 0 ya avisados",
        ]
        and rc == 1
    )
    assert (ops / "guiones_propios_vistos_coordinadora.json").exists()
    assert (ops / "guiones_propios_vistos_supervisora.json").exists()


def test_231y_y10_borrado(tmp_path: Path, monkeypatch) -> None:
    """y10-borrado: deleted paths leave no stale hash."""
    ops, flight = _world(tmp_path, monkeypatch)
    path, other = ops / "a.sh", ops / "b.sh"
    _write(path, "inventa_cosa.py\n")
    _write(other, "inventa_cosa.py\n")
    gp.revisa("coordinadora", ops, flight, tmp_path, 2000)
    path.unlink()
    gp.revisa("coordinadora", ops, flight, tmp_path, 2002)
    roster = json.loads((flight / "flight_roster.json").read_text(encoding="utf-8"))
    roster["active_roles"]["orquestador"]["since"] = dt.datetime.fromtimestamp(
        time.time() + 3600, dt.timezone.utc
    ).isoformat()
    (flight / "flight_roster.json").write_text(json.dumps(roster), encoding="utf-8")
    gp.revisa("coordinadora", ops, flight, tmp_path, time.time() + 7200)
    gp.revisa("coordinadora", ops, flight, tmp_path, time.time() + 7300)
    state = json.loads(
        (ops / "guiones_propios_vistos_coordinadora.json").read_text(encoding="utf-8")
    )
    assert "ops/a.sh" not in state["huellas"] and "ops/b.sh" in state["huellas"]


def test_231y_y08_copia(tmp_path: Path, monkeypatch) -> None:
    """y08-copia: ctime keeps a copied file visible despite an old mtime."""
    ops, flight = _world(tmp_path, monkeypatch)
    path = ops / "a.sh"
    _write(path, "inventa_cosa.py\n")
    os.utime(path, (time.time() - 864000, time.time() - 864000))
    roster = json.loads((flight / "flight_roster.json").read_text(encoding="utf-8"))
    roster["active_roles"]["orquestador"]["since"] = dt.datetime.fromtimestamp(
        time.time() - 3600, dt.timezone.utc
    ).isoformat()
    (flight / "flight_roster.json").write_text(json.dumps(roster), encoding="utf-8")
    lines, rc = gp.revisa("coordinadora", ops, flight, tmp_path, time.time())
    assert (
        lines
        == [
            "AVISO guion-propio A-01 actividad uno: ops/a.sh | manda activity.md:1",
            "guiones propios: 1 nuevos, 0 ya avisados",
        ]
        and rc == 1
    )


def test_231y_y08_no_lee_lo_viejo(tmp_path: Path, monkeypatch) -> None:
    """y08-no-lee-lo-viejo: content is not read before the cutoff."""
    ops, flight = _world(tmp_path, monkeypatch)
    path = ops / "a.sh"
    _write(path, "inventa_cosa.py\n")
    future = time.time() + 3600
    roster = json.loads((flight / "flight_roster.json").read_text(encoding="utf-8"))
    roster["active_roles"]["orquestador"]["since"] = dt.datetime.fromtimestamp(
        future, dt.timezone.utc
    ).isoformat()
    (flight / "flight_roster.json").write_text(json.dumps(roster), encoding="utf-8")
    original = Path.read_bytes

    def forbidden(current: Path) -> bytes:
        """Before: an old script is selected. During: forbid content reads. After: the guard is observable."""
        if current == path:
            raise AssertionError("old script was read")
        return original(current)

    monkeypatch.setattr(Path, "read_bytes", forbidden)
    assert gp.revisa("coordinadora", ops, flight, tmp_path, time.time()) == (
        ["guiones propios: 0 nuevos, 0 ya avisados"],
        0,
    )


def test_231y_y08_hora(tmp_path: Path, monkeypatch) -> None:
    """y08-hora: the first clock value becomes ultima_mirada."""
    ops, flight = _world(tmp_path, monkeypatch)
    values = iter((7000.0, 8000.0))
    monkeypatch.setattr(gp.time, "time", lambda: next(values))
    assert gp.revisa("coordinadora", ops, flight, tmp_path) == (
        ["guiones propios: 0 nuevos, 0 ya avisados"],
        0,
    )
    state = json.loads(
        (ops / "guiones_propios_vistos_coordinadora.json").read_text(encoding="utf-8")
    )
    assert state["ultima_mirada"] == 7000.0


@pytest.mark.parametrize("with_state", (True, False))
def test_231y_y08_no_se_mueve(tmp_path: Path, monkeypatch, with_state: bool) -> None:
    """y08-no-se-mueve: partial scans preserve the previous timestamp and hashes."""
    ops, flight = _world(tmp_path, monkeypatch)
    (flight / "diseno" / "co901").rmdir()
    (flight / "diseno").rmdir()
    _write(ops / "a.sh", "inventa_cosa.py\n")
    state_path = ops / "guiones_propios_vistos_coordinadora.json"
    if with_state:
        state_path.write_text(
            json.dumps({"version": 1, "ultima_mirada": 10.0, "huellas": {}}),
            encoding="utf-8",
        )
    first, first_rc = gp.revisa("coordinadora", ops, flight, tmp_path, 2000)
    second, second_rc = gp.revisa("coordinadora", ops, flight, tmp_path, 2001)
    assert first_rc == 2 and second_rc == 2
    assert first[-1] == "guiones propios: 1 nuevos, 0 ya avisados"
    assert second[-1] == "guiones propios: 0 nuevos, 1 ya avisados"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["ultima_mirada"] == (10.0 if with_state else None)
    assert "ops/a.sh" in state["huellas"]


def test_231y_y09_una_linea(tmp_path: Path, monkeypatch) -> None:
    """y09: ten scripts are grouped into one ordered notice."""
    ops, flight = _world(tmp_path, monkeypatch)
    for index in range(10):
        _write(ops / f"a{index}.sh", "inventa_cosa.py\n")
    lines, rc = gp.revisa("coordinadora", ops, flight, tmp_path, 2000)
    assert (
        lines
        == [
            "AVISO guion-propio A-01 actividad uno: "
            + ", ".join(f"ops/a{index}.sh" for index in range(10))
            + " | manda activity.md:1",
            "guiones propios: 10 nuevos, 0 ya avisados",
        ]
        and rc == 1
    )


def test_231y_y10_otro_nombre(tmp_path: Path, monkeypatch) -> None:
    """y10-otro-nombre: equal bytes under a new name are new once."""
    ops, flight = _world(tmp_path, monkeypatch)
    _write(ops / "a.sh", "inventa_cosa.py\n")
    gp.revisa("coordinadora", ops, flight, tmp_path, 2000)
    _write(ops / "b.sh", "inventa_cosa.py\n")
    lines, rc = gp.revisa("coordinadora", ops, flight, tmp_path, 2001)
    assert (
        lines
        == [
            "AVISO guion-propio A-01 actividad uno: ops/b.sh | manda activity.md:1",
            "guiones propios: 1 nuevos, 1 ya avisados",
        ]
        and rc == 1
    )


@pytest.mark.parametrize(
    "case", ("ausente", "sin-since", "ilegible", "sin-zona", "ambas")
)
def test_231y_y12_roster(tmp_path: Path, monkeypatch, case: str) -> None:
    """y12-roster: every roster failure stops without scanning or state writes."""
    ops, flight = _world(tmp_path, monkeypatch)
    _write(ops / "a.sh", "inventa_cosa.py\n")
    roster_path = flight / "flight_roster.json"
    if case == "ausente":
        roster_path.unlink()
    else:
        data = json.loads(roster_path.read_text(encoding="utf-8"))
        if case == "sin-since":
            del data["active_roles"]["orquestador"]["since"]
        elif case == "ilegible":
            data["active_roles"]["orquestador"]["since"] = "bad"
        elif case == "sin-zona":
            data["active_roles"]["orquestador"]["since"] = "2020-01-01T00:00:00"
        else:
            data["active_roles"]["coordinadora"] = data["active_roles"]["orquestador"]
        roster_path.write_text(json.dumps(data), encoding="utf-8")
    lines, rc = gp.revisa("coordinadora", ops, flight, tmp_path, 2000)
    assert (
        len(lines) == 1
        and lines[0].startswith("NO_MEDIDO guion-propio roster")
        and rc == 2
    )
    assert not (ops / "guiones_propios_vistos_coordinadora.json").exists()


def test_231y_y12_since_z(tmp_path: Path, monkeypatch) -> None:
    """y12-since-z: UTC Z is accepted."""
    ops, flight = _world(tmp_path, monkeypatch)
    data = json.loads((flight / "flight_roster.json").read_text(encoding="utf-8"))
    data["active_roles"]["orquestador"]["since"] = "2020-01-01T00:00:00Z"
    (flight / "flight_roster.json").write_text(json.dumps(data), encoding="utf-8")
    _write(ops / "a.sh", "inventa_cosa.py\n")
    assert gp.revisa("coordinadora", ops, flight, tmp_path, 2000)[1] == 1


@pytest.mark.parametrize(
    "bad",
    (
        "{",
        "[]",
        '{"version":1,"ultima_mirada":"x","huellas":{}}',
        '{"version":1,"ultima_mirada":1,"huellas":{"x":2}}',
    ),
)
def test_231y_y12_estado(tmp_path: Path, monkeypatch, bad: str) -> None:
    """y12-estado: malformed state is reported without changing bytes."""
    ops, flight = _world(tmp_path, monkeypatch)
    _write(ops / "a.sh", "inventa_cosa.py\n")
    state_path = ops / "guiones_propios_vistos_coordinadora.json"
    state_path.write_text(bad, encoding="utf-8")
    before = state_path.read_bytes()
    lines, rc = gp.revisa("coordinadora", ops, flight, tmp_path, 2000)
    assert lines[0].startswith("NO_MEDIDO guion-propio estado: estado ilegible")
    assert state_path.name in lines[0]
    assert (
        lines[1:]
        == [
            "AVISO guion-propio A-01 actividad uno: ops/a.sh | manda activity.md:1",
            "guiones propios: 1 nuevos, 0 ya avisados",
        ]
        and rc == 2
    )
    assert state_path.read_bytes() == before


def test_231y_y12_no_guarda(tmp_path: Path, monkeypatch) -> None:
    """y12-no-guarda: atomic replacement failure is reported after the alert."""
    ops, flight = _world(tmp_path, monkeypatch)
    _write(ops / "a.sh", "inventa_cosa.py\n")
    monkeypatch.setattr(
        gp.os, "replace", lambda *_args: (_ for _ in ()).throw(OSError("blocked"))
    )
    lines, rc = gp.revisa("coordinadora", ops, flight, tmp_path, 2000)
    assert (
        lines
        == [
            "AVISO guion-propio A-01 actividad uno: ops/a.sh | manda activity.md:1",
            "NO_MEDIDO guion-propio estado: no se pudo guardar: blocked",
            "guiones propios: 1 nuevos, 0 ya avisados",
        ]
        and rc == 2
    )
    assert [path.name for path in ops.iterdir()] == ["a.sh"]


def test_231y_y12_guion_ilegible(tmp_path: Path, monkeypatch) -> None:
    """y12-guion-ilegible: one unreadable script does not hide a good alert."""
    ops, flight = _world(tmp_path, monkeypatch)
    bad, good = ops / "a.sh", ops / "b.sh"
    _write(bad, "inventa_cosa.py\n")
    _write(good, "inventa_cosa.py\n")
    original = Path.read_bytes

    def broken(path: Path) -> bytes:
        """Before: one script is unreadable. During: raise only for that path. After: other scripts remain measurable."""
        if path == bad:
            raise PermissionError("blocked")
        return original(path)

    monkeypatch.setattr(Path, "read_bytes", broken)
    lines, rc = gp.revisa("coordinadora", ops, flight, tmp_path, 2000)
    assert (
        lines
        == [
            "NO_MEDIDO guion-propio guion ops/a.sh: blocked",
            "AVISO guion-propio A-01 actividad uno: ops/b.sh | manda activity.md:1",
            "guiones propios: 1 nuevos, 0 ya avisados",
        ]
        and rc == 2
    )


def test_231y_y12_desaparece(tmp_path: Path, monkeypatch) -> None:
    """y12-desaparece: a vanished script is ignored while another alerts."""
    ops, flight = _world(tmp_path, monkeypatch)
    gone, good = ops / "a.sh", ops / "b.sh"
    _write(gone, "inventa_cosa.py\n")
    _write(good, "inventa_cosa.py\n")
    original = Path.read_bytes

    def vanished(path: Path) -> bytes:
        """Before: one script vanishes during reading. During: raise FileNotFoundError. After: the other script is read."""
        if path == gone:
            raise FileNotFoundError("gone")
        return original(path)

    monkeypatch.setattr(Path, "read_bytes", vanished)
    lines, rc = gp.revisa("coordinadora", ops, flight, tmp_path, 2000)
    assert (
        lines
        == [
            "AVISO guion-propio A-01 actividad uno: ops/b.sh | manda activity.md:1",
            "guiones propios: 1 nuevos, 0 ya avisados",
        ]
        and rc == 1
    )


def test_231y_y12_nada(tmp_path: Path, monkeypatch) -> None:
    """y12-nada: an empty scope is a successful complete measurement."""
    ops, flight = _world(tmp_path, monkeypatch)
    (flight / "diseno" / "co901").rmdir()
    lines, rc = gp.revisa("coordinadora", ops, flight, tmp_path, 2000)
    assert lines == ["guiones propios: 0 nuevos, 0 ya avisados"] and rc == 0
    state = json.loads(
        (ops / "guiones_propios_vistos_coordinadora.json").read_text(encoding="utf-8")
    )
    assert state["ultima_mirada"] == 2000


def test_231y_y11_extensiones(tmp_path: Path, monkeypatch) -> None:
    """y11: exactly the five supported extensions are scanned."""
    ops, flight = _world(tmp_path, monkeypatch)
    for suffix in (".sh", ".py", ".ps1", ".cmd", ".BAT", ".txt", ".md"):
        _write(ops / f"x{suffix}", "inventa_cosa.py\n")
    lines, rc = gp.revisa("coordinadora", ops, flight, tmp_path, 2000)
    assert (
        lines
        == [
            "AVISO guion-propio A-01 actividad uno: ops/x.BAT, ops/x.cmd, ops/x.ps1, ops/x.py, ops/x.sh | manda activity.md:1",
            "guiones propios: 5 nuevos, 0 ya avisados",
        ]
        and rc == 1
    )


@pytest.mark.parametrize("kind", ("ops", "diseno", "mapa", "mapa-sin-programas"))
def test_231y_y12_no_medido(tmp_path: Path, monkeypatch, kind: str) -> None:
    """y12: measurement failures return rc 2 with a named diagnostic."""
    ops, flight = _world(tmp_path, monkeypatch)
    if kind == "ops":
        ops.rmdir()
    elif kind == "diseno":
        (flight / "diseno" / "co901").rmdir()
        (flight / "diseno").rmdir()
    elif kind == "mapa":
        monkeypatch.setattr(
            gp,
            "indice_actividades",
            lambda _root: (_ for _ in ()).throw(ValueError("bad map")),
        )
    else:
        monkeypatch.setattr(
            gp,
            "indice_actividades",
            lambda _root: {
                "A-01": {"programa": "ninguno", "nombre": "x", "dueno": "x"}
            },
        )
    lines, rc = gp.revisa("coordinadora", ops, flight, tmp_path, 2000)
    if kind == "ops":
        assert (
            lines
            == [
                f"NO_MEDIDO guion-propio ops-dir: no existe {ops}",
                "guiones propios: 0 nuevos, 0 ya avisados",
            ]
            and not ops.exists()
        )
    elif kind == "diseno":
        assert lines == [
            f"NO_MEDIDO guion-propio diseno: no existe {flight / 'diseno'}",
            "guiones propios: 0 nuevos, 0 ya avisados",
        ]
    elif kind == "mapa":
        assert lines == ["NO_MEDIDO guion-propio mapa: bad map"]
        assert not list(ops.glob("guiones_propios_vistos_*.json"))
    else:
        assert lines == ["NO_MEDIDO guion-propio mapa: no hay programas"]
        assert not list(ops.glob("guiones_propios_vistos_*.json"))
    assert rc == 2


def test_231y_y12_cli(tmp_path: Path, monkeypatch) -> None:
    """y12-cli: the command line prints the same alert contract."""
    ops, flight = _world(tmp_path, monkeypatch)
    _write(ops / "a.sh", "inventa_cosa.py\n")
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        rc = gp.main(
            [
                "--ops-dir",
                str(ops),
                "--flight-dir",
                str(flight),
                "--rol",
                "coordinadora",
                "--motor-root",
                str(tmp_path),
            ]
        )
    assert (
        output.getvalue().splitlines()
        == [
            "AVISO guion-propio A-01 actividad uno: ops/a.sh | manda activity.md:1",
            "guiones propios: 1 nuevos, 0 ya avisados",
        ]
        and rc == 1
    )
