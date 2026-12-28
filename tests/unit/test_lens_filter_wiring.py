"""El filtro de salida de lente CABLEADO a run_pipeline (WOT-2026-039c).

027o entrego el mecanismo (`filter_lens_output`) y NADIE lo consumia: un guard
que nadie invoca es una norma, no una barrera. Estos tests fijan el cableado
productivo, que es lo unico que convierte el mecanismo en barrera:

  - el flag `lens_output_filter` gobierna: AUSENTE = OFF = conducta heredada
    (aditividad real: los pipelines que no lo declaran no cambian);
  - con el flag ON, una salida de challenger que no cumple el schema
    lens-answer/v1 se marca `discarded_reason`, NO alimenta el prior de la
    ronda siguiente, y se registra en el scorecard como no-aportacion;
  - la RONDA 0 (premise_check, invariante del dispatcher) queda EXENTA: su
    respuesta legitima no trae bloque cite y quedaria siempre descartada.

Hermetico: transport inyectado, sin red ni backends.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest


_MOTOR_ROOT = Path(__file__).resolve().parents[2]
if str(_MOTOR_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(_MOTOR_ROOT / "scripts"))

import ensemble_dispatch as ed  # noqa: E402
import filter_lens_output as flo  # noqa: E402


_CITED_FILE = "scripts/real_module.py"


def _config(*, filter_on: bool) -> dict:
    pipe = {
        "proposer": "p",
        "challenger": "c",
        "rubric": "r.md",
        "max_rounds": 1,
    }
    if filter_on:
        pipe["lens_output_filter"] = True
    return {
        "backends": {
            "fake": {"type": "api", "base_url": "http://x", "api_key_env": "NONE"}
        },
        "ensemble_profiles": {
            "p": {
                "backend": "fake",
                "channel": "api",
                "data_sensitivity": "public",
                "backend_key": "BA01",
            },
            "c": {
                "backend": "fake",
                "channel": "api",
                "data_sensitivity": "public",
                "backend_key": "BA11",
            },
        },
        "ensemble_pipelines": {"pipe": pipe},
        "ensemble_private_roots": [],
        # WOT-2026-221e: registro minimo veraz para que el gate fail-closed de
        # 221c recorra la ruta PRODUCTIVA; el gate sigue intacto y sin registro rechaza.
        "ensemble_registry": {
            "backend_keys": {
                "BA01": {"status": "active", "nivel": "medio", "niveles": ["medio"]},
                "BA11": {"status": "active", "nivel": "medio", "niveles": ["medio"]},
            },
            "roles": {"U4": {"nivel": "medio"}},
            "uso_maximo_por_tipo": {"medio": 7000},
        },
    }


def _workspace(tmp_path: Path) -> Path:
    """Destino-rol con el fichero que las citas legitimas apuntan."""
    (tmp_path / "scripts").mkdir(parents=True)
    (tmp_path / "scripts" / "real_module.py").write_text(
        "import os\nDEFAULT_ENCODING = 'utf-8'\ndef run():\n    return 42\n",
        encoding="utf-8",
    )
    return tmp_path


def _run(tmp_path: Path, replies: list[str], *, filter_on: bool) -> list[dict]:
    root = _workspace(tmp_path)
    seq = iter(replies)

    def transport(profile, backend_cfg, messages, timeout):
        return next(seq)

    return ed.run_pipeline(
        "pipe",
        config=_config(filter_on=filter_on),
        project_root=root,
        ticket="WOT-2026-039c",
        task_type="code-review",
        payload="material",
        sensitivity="public",
        transport=transport,
        max_rounds=1,
    )


def _scorecard_rows(root: Path) -> list[dict]:
    path = root / ed.SCORECARD_REL
    if not path.is_file():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def test_flag_absent_keeps_legacy_behaviour(tmp_path: Path):
    """ADITIVIDAD: sin la clave, ninguna salida se descarta.

    Es la aditividad REAL, no nominal: los pipelines existentes usan replies
    en prosa que el filtro nuevo descartaria. Si el default fuera ON, este
    test (y los del dispatcher) caerian -- que es exactamente lo que el
    CF-audit exigio evitar.
    """
    transcript = _run(tmp_path, ["prosa", "prosa", "prosa", "prosa"], filter_on=False)

    assert transcript
    assert not any("discarded_reason" in t for t in transcript)


def test_challenger_output_without_cite_is_discarded(tmp_path: Path):
    """Con el flag ON, la cita ausente se marca como fabricada y no alimenta el prior."""
    transcript = _run(
        tmp_path,
        [
            "PREMISES-OK",  # r0 proposer
            "PREMISES-OK",  # r0 challenger (EXENTO del filtro)
            "propuesta del proposer",  # r1 proposer
            "Hay un bug, creeme.",  # r1 challenger: prosa sin cite
        ],
        filter_on=True,
    )

    challenger_r1 = [
        t for t in transcript if t["ronda"] == 1 and t["rol"] == "challenger"
    ]
    assert challenger_r1, transcript
    entry = challenger_r1[0]
    assert "discarded_reason" in entry, entry
    assert "fabricated_citation" in entry["discarded_reason"]
    # La salida se CONSERVA integra (auditabilidad): no se omite ni se vacia.
    assert entry["reply"] == "Hay un bug, creeme."


def test_round_zero_challenger_is_exempt(tmp_path: Path):
    """La ronda 0 es premise_check: su respuesta legitima no trae cite.

    Sin la exencion, el filtro vaciaria SIEMPRE el premise_check, que es
    invariante del dispatcher y la unica defensa contra premisas falsas.
    """
    transcript = _run(
        tmp_path,
        ["PREMISES-OK", "PREMISES-OK", "propuesta", "Hay un bug, creeme."],
        filter_on=True,
    )

    round_zero = [t for t in transcript if t["ronda"] == 0]
    assert round_zero
    assert not any("discarded_reason" in t for t in round_zero)


def test_valid_cite_objection_is_not_discarded(tmp_path: Path):
    """Anti-falso-positivo: una objecion con cita verificada SI pasa.

    Un filtro que descarta aportacion legitima ensena al operador a apagarlo.
    """
    good = (
        "Incorrecto: la premisa es falsa, devuelve un literal.\n\n"
        "```cite\n"
        f"path: {_CITED_FILE}\n"
        "line: 4\n"
        "quote: return 42\n"
        "```\n"
    )
    transcript = _run(
        tmp_path, ["PREMISES-OK", "PREMISES-OK", "propuesta", good], filter_on=True
    )

    challenger_r1 = [
        t for t in transcript if t["ronda"] == 1 and t["rol"] == "challenger"
    ]
    assert challenger_r1
    assert "discarded_reason" not in challenger_r1[0], challenger_r1[0]


def _088a_git(repo: Path, *args: str) -> str:
    """Ejecuta git en un repositorio de juguete y devuelve stdout limpio.

    Before: `repo` es una raiz git inicializada y `args` es una orden segura.
    During: ejecuta git sin cambiar la configuracion global del usuario.
    After: devuelve stdout sin espacios finales o lanza si git falla.
    """
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _088a_repos(tmp_path: Path) -> tuple[Path, Path, str, str, str, str]:
    """Crea motor y destino con un blob citable que despues se borra.

    Before: `tmp_path` es un directorio temporal vacio.
    During: inicializa dos repositorios y confirma una linea con tildes.
    After: devuelve ambas raices, el sha del motor y el texto de la linea.
    """
    tmp_path.mkdir(parents=True, exist_ok=True)
    motor = tmp_path / "motor"
    destino = tmp_path / "destino"
    motor_line = 'Juzgado = "acci\u00f3n v\u00e1lida"'
    destino_line = 'Juzgado = "revisi\u00f3n p\u00fablica"'
    for repo, line in ((motor, motor_line), (destino, destino_line)):
        repo.mkdir()
        _088a_git(repo, "init", "-q")
        (repo / "src").mkdir()
        (repo / "src" / "juzgado.txt").write_text(line + "\n", encoding="utf-8")
        _088a_git(repo, "add", "src/juzgado.txt")
        _088a_git(
            repo,
            "-c",
            "user.name=088a",
            "-c",
            "user.email=088a@example.invalid",
            "commit",
            "-q",
            "-m",
            "seed",
        )
    motor_sha = _088a_git(motor, "rev-parse", "HEAD")
    destino_sha = _088a_git(destino, "rev-parse", "HEAD")
    link_dir = destino / ".agent" / "config"
    link_dir.mkdir(parents=True, exist_ok=True)
    (link_dir / "motor_destination_link.json").write_text(
        json.dumps(
            {
                "motor_root": str(motor),
                "destination_root": str(destino),
                "motor_version": "test",
                "destination_id": destino.name,
                "ticket_prefix": "WOT",
                "created_at": "2026-12-28T00:00:00+00:00",
                "manifest_version": "1.0",
            }
        ),
        encoding="utf-8",
    )
    (motor / "src" / "juzgado.txt").unlink()
    (destino / "src" / "juzgado.txt").unlink()
    return motor, destino, motor_sha, destino_sha, motor_line, destino_line


def _088a_cite(line: str) -> str:
    """Construye una cita exacta para la linea del fixture.

    Before: `line` es el contenido de una linea del blob confirmado.
    During: inserta el bloque lens-answer/v1 con la ruta relativa esperada.
    After: devuelve una respuesta que el medidor puede verificar.
    """
    return (
        "Hallazgo revisado.\n\n"
        "```cite\n"
        "path: src/juzgado.txt\n"
        "line: 1\n"
        f"quote: {line}\n"
        "```"
    )


def _088a_commit_exists(repo: Path, sha: str) -> bool:
    """Comprueba si un repositorio puede leer un commit concreto.

    Before: `repo` es una raiz git y `sha` un identificador de commit.
    During: consulta `git cat-file` sin modificar configuracion ni arbol.
    After: devuelve True solo si el objeto commit existe en esa raiz.
    """
    result = subprocess.run(
        ["git", "-C", str(repo), "cat-file", "-e", f"{sha}^{{commit}}"],
        capture_output=True,
        text=True,
    )
    return result.returncode == 0


def _088a_dispatch_config() -> dict:
    """Devuelve la configuracion minima de dispatcher para las rondas nuevas.

    Before: no requiere estado externo.
    During: reutiliza el fixture de perfiles y desactiva el filtro de pipeline.
    After: devuelve una configuracion aislada para `run_loop_round`.
    """
    return _config(filter_on=False)


def _088a_nonce(destino: Path, sha: str) -> str:
    """Emite el nonce previo que identifica la ronda de prueba.

    Before: `destino` es el root del proyecto y `sha` el commit bajo revision.
    During: registra el nonce mediante la API productiva.
    After: devuelve el valor emitido.
    """
    nonce, _path = ed.emit_nonce(
        destino,
        commit_sha=sha,
        loop_id="L-088A",
        issuer_role="orchestrator",
        issuer_backend_key="BA01",
        nonce="nonce-088a",
    )
    return nonce


def _088a_run(tmp_path: Path, monkeypatch, reply: str, **kwargs):
    """Despacha una ronda citable y devuelve la respuesta, llamadas y filas.

    Before: `reply` es la salida falsa del perfil.
    During: prepara repositorios, nonce y transporte capturador.
    After: devuelve respuesta, llamadas, filas y los datos de ambos repositorios.
    """
    motor, destino, sha, _destino_sha, line, _destino_line = _088a_repos(tmp_path)
    monkeypatch.setattr(ed, "MOTOR_ROOT", motor)
    calls = []

    def fake_send(profile_name, messages, **_ignored):
        calls.append((profile_name, messages))
        return reply

    monkeypatch.setattr(ed, "send_to_profile", fake_send)
    nonce = _088a_nonce(destino, sha)
    result = ed.run_loop_round(
        "c",
        "material",
        config=_088a_dispatch_config(),
        project_root=destino,
        ticket="WOT-2026-088a",
        task_type=kwargs.pop("task_type", "prose"),
        rol="challenger",
        phase="MANAGER_REVIEW",
        loop_id="L-088A",
        backend_key="BA11",
        sensitivity="public",
        commit_sha=kwargs.pop("commit_sha", sha),
        challenge_nonce=kwargs.pop("challenge_nonce", nonce),
        **kwargs,
    )
    return (
        result,
        calls,
        list(ed.read_scorecard_unified(destino)),
        motor,
        destino,
        sha,
        line,
    )


@pytest.mark.parametrize("case", ["code-review", "prose"], ids=["code-review", "prose"])
def test_088a_a01_la_ronda_que_cuenta_lleva_el_formato(tmp_path, monkeypatch, case):
    """WOT-2026-088a a-01: las rondas contables envian el formato una vez.

    Before: code-review y prose tienen commit y nonce.
    During: captura el mensaje enviado y su fila de scorecard.
    After: verifica formato, hash y bytes del material ampliado.
    """
    _result, calls, rows, _motor, _destino, _sha, _line = _088a_run(
        tmp_path, monkeypatch, "respuesta", task_type=case
    )
    assert len(calls) == 1, f"a-01 llamadas={calls!r}"
    assert len(rows) == 1, f"a-01 filas={rows!r}"
    sent = calls[0][1][0]["content"]
    assert sent.count(ed.lens_cites.FORMATO_CITA) == 1, f"a-01 formato={sent!r}"
    assert sent == "material\n\n" + ed.lens_cites.FORMATO_CITA + "\n", (
        f"a-01 mensaje={sent!r}"
    )
    assert rows[0]["bundle_sha256"] == hashlib.sha256(sent.encode()).hexdigest(), (
        f"a-01 hash={rows[0]['bundle_sha256']!r}"
    )
    assert rows[0]["input_bytes"] == len(sent.encode()), (
        f"a-01 bytes={rows[0]['input_bytes']!r}"
    )


@pytest.mark.parametrize(
    "case",
    ["exploracion", "sin_commit", "sin_nonce"],
    ids=["exploracion", "sin_commit", "sin_nonce"],
)
def test_088a_a02_la_ronda_que_no_cuenta_no_cambia(tmp_path, monkeypatch, capsys, case):
    """WOT-2026-088a a-02: exploracion o par incompleto no amplia material.

    Before: la ronda tiene exploracion, commit ausente o nonce ausente.
    During: despacha material sin plantilla y lee la fila.
    After: conserva material y deja `cita` nula sin aviso.
    """
    kwargs = (
        {"task_type": "exploracion"}
        if case == "exploracion"
        else {"commit_sha": None}
        if case == "sin_commit"
        else {"challenge_nonce": None}
    )
    _result, calls, rows, *_ = _088a_run(tmp_path, monkeypatch, "r", **kwargs)
    assert len(calls) == 1, f"a-02 llamadas={calls!r}"
    assert len(rows) == 1, f"a-02 filas={rows!r}"
    assert calls[0][1][0]["content"] == "material", "a-02 material no debe cambiar"
    assert rows[0]["cita"] is None, f"a-02 cita={rows[0]['cita']!r}"
    assert "CITA" not in capsys.readouterr().err, "a-02 stderr no debe avisar cita"


def test_088a_a03_el_sustituto_recibe_un_apartado(tmp_path, monkeypatch):
    """WOT-2026-088a a-03: el sustituto recibe el material original.

    Before: el primer perfil falla por cuota y el segundo pertenece a la familia.
    During: captura ambos mensajes y las filas escritas.
    After: el primero lleva formato y el sustituto recibe el original.
    """
    config = _088a_dispatch_config()
    monkeypatch.setattr(
        ed, "MODEL_FAMILY_MAP", {("fake", "m1"): "glm", ("fake", "m2"): "glm"}
    )
    monkeypatch.setattr(ed, "smoke_profile", lambda name, *, config: {"alive": True})
    monkeypatch.setattr(ed, "resolve_similar_fallback", lambda *_a, **_kw: "c")
    calls = []

    def fake_send(profile_name, messages, **_ignored):
        calls.append((profile_name, messages[0]["content"]))
        if len(calls) == 1:
            raise ed.TransportError("HTTP 402", status=402, body="quota")
        return "sustituto"

    monkeypatch.setattr(ed, "send_to_profile", fake_send)
    motor, destino, sha, _destino_sha, _motor_line, _line = _088a_repos(tmp_path)
    monkeypatch.setattr(ed, "MOTOR_ROOT", motor)
    nonce = _088a_nonce(destino, sha)
    ed.run_loop_round(
        "p",
        "material",
        config=config,
        project_root=destino,
        ticket="WOT-2026-088a",
        task_type="prose",
        rol="challenger",
        phase="MANAGER_REVIEW",
        loop_id="L-088A",
        backend_key="BA01",
        sensitivity="public",
        commit_sha=sha,
        challenge_nonce=nonce,
    )
    rows = _scorecard_rows(destino)
    assert len(calls) == 2, f"a-03 llamadas={calls!r}"
    assert len(rows) == 2, f"a-03 filas={rows!r}"
    assert calls[0][1].count(ed.lens_cites.FORMATO_CITA) == 1, "a-03 primera cita"
    assert calls[1][1].count(ed.lens_cites.FORMATO_CITA) == 1, (
        "a-03 sustituto debe recibir apartado"
    )
    assert rows[0]["cita"] is None and rows[1]["cita"] == "sin_bloque", (
        f"a-03 citas={[row['cita'] for row in rows]!r}"
    )


@pytest.mark.parametrize("case", ["python", "orden"], ids=["python", "orden"])
def test_088a_a06_loop_round_escribe_cita(tmp_path, monkeypatch, capsys, case):
    """WOT-2026-088a a-06: Python y CLI conservan la respuesta y registran cita.

    Before: la respuesta contiene una cita verificable y existe el par de cierre.
    During: ejecuta la llamada Python o la orden CLI segun el caso.
    After: conserva stdout/respuesta y registra `cita == ok`.
    """
    motor, destino, sha, _destino_sha, line, _destino_line = _088a_repos(tmp_path)
    monkeypatch.setattr(ed, "MOTOR_ROOT", motor)
    reply = _088a_cite(line)
    monkeypatch.setattr(ed, "send_to_profile", lambda *_a, **_kw: reply)
    nonce = _088a_nonce(destino, sha)
    material = destino / "material.md"
    material.write_text("material", encoding="utf-8")
    if case == "python":
        returned = ed.run_loop_round(
            "c",
            "material",
            config=_088a_dispatch_config(),
            project_root=destino,
            ticket="WOT-2026-088a",
            task_type="prose",
            rol="challenger",
            phase="MANAGER_REVIEW",
            loop_id="L-088A",
            backend_key="BA11",
            sensitivity="public",
            commit_sha=sha,
            challenge_nonce=nonce,
        )
        captured = capsys.readouterr()
        assert captured.out == "", "a-06 stdout Python debe estar vacio"
    else:
        monkeypatch.setattr(ed, "load_motor_config", lambda: _088a_dispatch_config())
        rc = ed.main(
            [
                "loop-round",
                "--profile",
                "c",
                "--content-file",
                str(material),
                "--ticket",
                "WOT-2026-088a",
                "--task-type",
                "prose",
                "--rol",
                "challenger",
                "--phase",
                "MANAGER_REVIEW",
                "--loop-id",
                "L-088A",
                "--backend-key",
                "BA11",
                "--commit-sha",
                sha,
                "--challenge-nonce",
                nonce,
                "--data-sensitivity",
                "public",
                "--project-root",
                str(destino),
            ]
        )
        assert rc == 0, f"a-06 rc={rc!r}"
        captured = capsys.readouterr()
        assert captured.out == reply + "\n", f"a-06 stdout={captured.out!r}"
        returned = reply
    rows = list(ed.read_scorecard_unified(destino))
    assert len(rows) == 1, f"a-06 filas={rows!r}"
    assert returned == reply, "a-06 respuesta Python alterada"
    assert rows[0]["cita"] == "ok", f"a-06 cita={rows[0]['cita']!r}"
    assert rows[0]["outcome"] is None, f"a-06 outcome={rows[0]['outcome']!r}"
    assert rows[0]["failure_mode"] is None, (
        f"a-06 failure_mode={rows[0]['failure_mode']!r}"
    )


@pytest.mark.parametrize(
    "case", ["medir", "sumar", "ilegible"], ids=["medir", "sumar", "ilegible"]
)
def test_088a_a08_loop_round_registra_aunque_falle(tmp_path, monkeypatch, capsys, case):
    """WOT-2026-088a a-08: fallos de medicion no impiden la fila.

    Before: la respuesta puede fallar al medir, sumar o leer el commit.
    During: ejecuta la ronda contra el scorecard temporal.
    After: conserva una fila y clasifica el estado sin abortar el registro.
    """
    motor, destino, sha, _destino_sha, line, _destino_line = _088a_repos(tmp_path)
    monkeypatch.setattr(ed, "MOTOR_ROOT", motor)
    reply = _088a_cite(line)
    monkeypatch.setattr(ed, "send_to_profile", lambda *_a, **_kw: reply)
    nonce = _088a_nonce(destino, sha)
    if case == "medir":
        monkeypatch.setattr(
            ed.lens_cites,
            "medir_cita",
            lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("x")),
        )
    elif case == "sumar":
        monkeypatch.setattr(
            ed,
            "read_scorecard_unified",
            lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("x")),
        )
    else:
        sha = "0" * 40
        reply = _088a_cite(line).replace("src/juzgado.txt", "src/no_existe.txt")
    returned = ed.run_loop_round(
        "c",
        "material",
        config=_088a_dispatch_config(),
        project_root=destino,
        ticket="WOT-2026-088a",
        task_type="prose",
        rol="challenger",
        phase="MANAGER_REVIEW",
        loop_id="L-088A",
        backend_key="BA11",
        sensitivity="public",
        commit_sha=sha,
        challenge_nonce=nonce,
    )
    rows = _scorecard_rows(destino)
    assert len(rows) == 1, f"a-08 filas={rows!r}"
    assert rows[0]["cita"] == ("no_medible" if case != "sumar" else "ok"), (
        f"a-08 cita={rows[0]['cita']!r}"
    )
    assert returned == reply, f"a-08 respuesta={returned!r}"
    if case == "sumar":
        assert (
            "AVISO CITAS: no se pudo sumar (RuntimeError)" in capsys.readouterr().err
        ), "a-08 falta aviso de suma"


@pytest.mark.parametrize("case", ["motor", "destino"], ids=["motor", "destino"])
def test_088a_a09_loop_round_lee_el_blob(tmp_path, monkeypatch, case):
    """WOT-2026-088a a-09: la cita se resuelve desde el blob confirmado.

    Before: el fichero existe solo como blob confirmado en una raiz admisible.
    During: elimina los arboles y mide la cita de la ronda.
    After: el estado es `ok` tanto para motor como para destino.
    """
    motor, destino, motor_sha, destino_sha, motor_line, destino_line = _088a_repos(
        tmp_path
    )
    sha, line, other_repo = (
        (motor_sha, motor_line, destino)
        if case == "motor"
        else (destino_sha, destino_line, motor)
    )
    assert not _088a_commit_exists(other_repo, sha), (
        f"a-09 commit legible en repo ajeno: {sha}"
    )
    monkeypatch.setattr(ed, "MOTOR_ROOT", motor)
    monkeypatch.setattr(ed, "send_to_profile", lambda *_a, **_kw: _088a_cite(line))
    nonce = _088a_nonce(destino, sha)
    ed.run_loop_round(
        "c",
        "material",
        config=_088a_dispatch_config(),
        project_root=destino,
        ticket="WOT-2026-088a",
        task_type="prose",
        rol="challenger",
        phase="MANAGER_REVIEW",
        loop_id="L-088A",
        backend_key="BA11",
        sensitivity="public",
        commit_sha=sha,
        challenge_nonce=nonce,
    )
    rows = list(ed.read_scorecard_unified(destino))
    assert len(rows) == 1, f"a-09 filas={rows!r}"
    assert rows[0]["cita"] == "ok", f"a-09 cita={rows[0]['cita']!r}"


@pytest.mark.parametrize(
    "case",
    ["vacia", "excepcion", "agent", "eventos"],
    ids=["vacia", "excepcion", "agent", "eventos"],
)
def test_088a_a12_vacia_o_fallida_no_se_mide(tmp_path, monkeypatch, capsys, case):
    """WOT-2026-088a a-12: salida vacia o de transporte no recibe medicion.

    Before: la respuesta es vacia, excepcion, fallo de agent o stream de eventos.
    During: ejecuta la ruta productiva y captura la fila resultante.
    After: no mide la cita y conserva el failure_mode vigente.
    """
    motor, destino, sha, _destino_sha, _motor_line, _line = _088a_repos(tmp_path)
    monkeypatch.setattr(ed, "MOTOR_ROOT", motor)
    config = _088a_dispatch_config()
    if case == "vacia":
        monkeypatch.setattr(ed, "send_to_profile", lambda *_a, **_kw: "")
    elif case == "excepcion":
        exception = ed.TransportError("HTTP 500", status=500, body="body")
        monkeypatch.setattr(
            ed,
            "send_to_profile",
            lambda *_a, **_kw: (_ for _ in ()).throw(exception),
        )
    elif case == "agent":
        config["ensemble_profiles"]["c"]["channel"] = "agent"
        monkeypatch.setattr(
            ed,
            "send_to_profile",
            lambda *_a, **_kw: ed._TRANSPORT_FAILED_PREFIX + "rc=1",
        )
    else:
        monkeypatch.setattr(
            ed,
            "send_to_profile",
            lambda *_a, **_kw: '{"type":"step_start"}\n{"type":"step_finish"}',
        )
    nonce = _088a_nonce(destino, sha)
    if case == "excepcion":
        with pytest.raises(ed.TransportError) as raised:
            ed.run_loop_round(
                "c",
                "material",
                config=config,
                project_root=destino,
                ticket="WOT-2026-088a",
                task_type="prose",
                rol="challenger",
                phase="MANAGER_REVIEW",
                loop_id="L-088A",
                backend_key="BA11",
                sensitivity="public",
                commit_sha=sha,
                challenge_nonce=nonce,
                no_substitute=True,
            )
        assert str(raised.value) == str(exception), f"a-12 excepcion={raised.value!r}"
    else:
        ed.run_loop_round(
            "c",
            "material",
            config=config,
            project_root=destino,
            ticket="WOT-2026-088a",
            task_type="prose",
            rol="challenger",
            phase="MANAGER_REVIEW",
            loop_id="L-088A",
            backend_key="BA11",
            sensitivity="public",
            commit_sha=sha,
            challenge_nonce=nonce,
        )
    rows = list(ed.read_scorecard_unified(destino))
    assert len(rows) == 1, f"a-12 filas={rows!r}"
    assert rows[0]["cita"] is None, f"a-12 cita={rows[0]['cita']!r}"
    if case == "vacia":
        expected_mode = ("no-aportacion", "shell_noise_only")
    elif case == "excepcion":
        expected_mode = (
            "no-aportacion",
            f"transport_failed: TransportError: {exception}",
        )
    elif case == "agent":
        failure_class = ed._classify_transport_failure(
            RuntimeError(ed._TRANSPORT_FAILED_PREFIX + "rc=1")
        )
        expected_mode = ("no-aportacion", f"transport_failed: rc=1; {failure_class}")
    else:
        expected_mode = ("no-aportacion", None)
    assert (rows[0]["outcome"], rows[0]["failure_mode"]) == expected_mode, (
        f"a-12 modo={(rows[0]['outcome'], rows[0]['failure_mode'])!r}"
    )
    assert "CITA" not in capsys.readouterr().err, "a-12 no debe avisar cita"


def test_088a_a13_se_mide_sin_clave_de_panel(tmp_path, monkeypatch):
    """WOT-2026-088a a-13: la medicion no depende del panel.

    Before: la configuracion no contiene `ensemble_pipelines`.
    During: despacha una respuesta citable por la ruta normal.
    After: registra una cita valida sin consultar un panel.
    """
    motor, destino, sha, _destino_sha, line, _destino_line = _088a_repos(tmp_path)
    monkeypatch.setattr(ed, "MOTOR_ROOT", motor)
    monkeypatch.setattr(ed, "send_to_profile", lambda *_a, **_kw: _088a_cite(line))
    config = _088a_dispatch_config()
    config.pop("ensemble_pipelines")
    nonce = _088a_nonce(destino, sha)
    ed.run_loop_round(
        "c",
        "material",
        config=config,
        project_root=destino,
        ticket="WOT-2026-088a",
        task_type="prose",
        rol="challenger",
        phase="MANAGER_REVIEW",
        loop_id="L-088A",
        backend_key="BA11",
        sensitivity="public",
        commit_sha=sha,
        challenge_nonce=nonce,
    )
    rows = list(ed.read_scorecard_unified(destino))
    assert len(rows) == 1, f"a-13 filas={rows!r}"
    assert rows[0]["cita"] == "ok", f"a-13 cita={rows[0]['cita']!r}"


@pytest.mark.parametrize("case", ["malo", "ok"], ids=["malo", "ok"])
def test_088a_a14_loop_round_avisa_por_stderr(tmp_path, monkeypatch, capsys, case):
    """WOT-2026-088a a-14: el aviso malo incluye formato y acumulados.

    Before: la respuesta tiene cita mala o valida segun el caso.
    During: despacha la ronda y captura stderr.
    After: el aviso conserva el formato exacto para estados malos y acumulados.
    """
    motor, destino, sha, _destino_sha, line, _destino_line = _088a_repos(tmp_path)
    monkeypatch.setattr(ed, "MOTOR_ROOT", motor)
    reply = "sin cita" if case == "malo" else _088a_cite(line)
    monkeypatch.setattr(ed, "send_to_profile", lambda *_a, **_kw: reply)
    nonce = _088a_nonce(destino, sha)
    ed.run_loop_round(
        "c",
        "material",
        config=_088a_dispatch_config(),
        project_root=destino,
        ticket="WOT-2026-088a",
        task_type="prose",
        rol="challenger",
        phase="MANAGER_REVIEW",
        loop_id="L-088A",
        backend_key="BA11",
        sensitivity="public",
        commit_sha=sha,
        challenge_nonce=nonce,
    )
    rows = list(ed.read_scorecard_unified(destino))
    assert len(rows) == 1, f"a-14 filas={rows!r}"
    captured = capsys.readouterr()
    assert captured.out == "", f"a-14 stdout={captured.out!r}"
    lines = captured.err.splitlines()
    start = next(
        index
        for index, value in enumerate(lines)
        if value.startswith(("AVISO CITA", "CITAS"))
    )
    err = "\n".join(lines[start:]) + "\n"
    counts = (
        "CITAS total: vistas=1 con_bloque=0 sin_bloque=1 no_verifica=0 no_medible=0\n"
        "CITAS BA11: vistas=1 con_bloque=0 sin_bloque=1 no_verifica=0 no_medible=0\n"
    )
    expected = (
        "AVISO CITA: sin_bloque\n" + ed.lens_cites.FORMATO_CITA + "\n" + counts
        if case == "malo"
        else "CITAS total: vistas=1 con_bloque=1 sin_bloque=0 no_verifica=0 no_medible=0\n"
        "CITAS BA11: vistas=1 con_bloque=1 sin_bloque=0 no_verifica=0 no_medible=0\n"
    )
    assert err == expected, f"a-14 stderr={err!r}"


def test_discarded_output_recorded_as_no_aportacion(tmp_path: Path):
    """El scorecard registra la salida descartada SIN vaciar la evidencia.

    Vaciar `reply` para forzar el outcome mentiria sobre lo que respondio el
    backend; por eso el registro usa `outcome_override` y conserva el texto.
    """
    root = _workspace(tmp_path)
    seq = iter(["PREMISES-OK", "PREMISES-OK", "propuesta", "Hay un bug, creeme."])

    def transport(profile, backend_cfg, messages, timeout):
        return next(seq)

    ed.run_pipeline(
        "pipe",
        config=_config(filter_on=True),
        project_root=root,
        ticket="WOT-2026-039c",
        task_type="code-review",
        payload="material",
        sensitivity="public",
        transport=transport,
        max_rounds=1,
    )

    rows = _scorecard_rows(root)
    discarded = [
        r
        for r in rows
        if r.get("rol") == "challenger"
        and r.get("ronda") == 1
        and r.get("outcome") == "no-aportacion"
    ]
    assert discarded, rows
    assert discarded[0]["failure_mode"]
    assert "creeme" in discarded[0]["evidencia"]


def test_041c_cite_to_a_real_motor_file_survives_the_production_route(tmp_path: Path):
    """WOT-2026-041c DoD (a) EN LA RUTA DE PRODUCCION, no en un unit test.

    `run_pipeline` pasa `project_root` (el DESTINO) como root del filtro, pero
    las lentes auditan artefactos del MOTOR. Antes del fix, esta cita -- a un
    fichero REAL del motor, con quote REAL leido del disco -- se descartaba
    como `fabricated_citation`, perdiendo justo la contribucion que cita
    codigo real.

    El quote se DERIVA del fichero vivo, nunca de un numero de linea recordado:
    una linea hardcodeada caduca en cuanto alguien edita el modulo, y el test
    se pondria rojo por staleness del fixture en vez de por el defecto (paso
    de verdad al medir este ticket).
    """
    cited_rel = "scripts/filter_lens_output.py"
    lines = (_MOTOR_ROOT / cited_rel).read_text(encoding="utf-8").splitlines()
    lineno = next(
        i for i, ln in enumerate(lines, 1) if ln.startswith("def classify_verdict")
    )

    good = (
        "Incorrecto: el validador resuelve las citas contra un unico root.\n\n"
        "```cite\n"
        f"path: {cited_rel}\n"
        f"line: {lineno}\n"
        f"quote: {lines[lineno - 1].strip()}\n"
        "```\n"
    )
    transcript = _run(
        tmp_path, ["PREMISES-OK", "PREMISES-OK", "propuesta", good], filter_on=True
    )

    challenger_r1 = [
        t for t in transcript if t["ronda"] == 1 and t["rol"] == "challenger"
    ]
    assert challenger_r1, transcript
    assert "discarded_reason" not in challenger_r1[0], challenger_r1[0]


def test_041c_fabricated_cite_still_discarded_in_the_production_route(tmp_path: Path):
    """WOT-2026-041c DoD (c) en la ruta real: el multi-root NO abre la puerta.

    Control negativo del test anterior: si el fix hubiera relajado la
    validacion (aceptar cualquier root, o rutas sin resolver), esta cita
    inventada tambien pasaria -- y el guard seria fail-open, PEOR que el
    defecto que arregla.
    """
    bad = (
        "Incorrecto: hay un bug grave aqui.\n\n"
        "```cite\n"
        "path: scripts/no_existe_ni_en_motor_ni_en_destino.py\n"
        "line: 3\n"
        "quote: def totalmente_inventado()\n"
        "```\n"
    )
    transcript = _run(
        tmp_path, ["PREMISES-OK", "PREMISES-OK", "propuesta", bad], filter_on=True
    )

    challenger_r1 = [
        t for t in transcript if t["ronda"] == 1 and t["rol"] == "challenger"
    ]
    assert challenger_r1, transcript
    entry = challenger_r1[0]
    assert "discarded_reason" in entry, entry
    assert "fabricated_citation" in entry["discarded_reason"], entry


def test_368a_challenger_receipt_does_not_replace_the_cite(tmp_path: Path):
    """El recibo valido no sustituye la cita exigida al challenger.

    Before: el challenger responde con objecion y recibo, pero sin cita.
    During: se valida el recibo directamente y se inspecciona el transcript real.
    After: el filtro acepta el recibo aislado y el dispatcher descarta la ronda.
    """
    reply = (
        "Incorrecto: releida la linea citada, la premisa falla.\n\n"
        "```receipt\n"
        "command: python scripts/check.py\n"
        "exit_code: 0\n"
        "path: scripts/real_module.py\n"
        "```\n"
    )
    transcript = _run(
        tmp_path,
        ["PREMISES-OK", "PREMISES-OK", "propuesta", reply],
        filter_on=True,
    )
    receipt_result = flo.filter_lens_output(reply, tmp_path)
    assert receipt_result == (True, "accepted", []), f"d-03 recibo: {receipt_result}"

    challenger_r1 = [
        entry
        for entry in transcript
        if entry["ronda"] == 1 and entry["rol"] == "challenger"
    ]
    assert len(challenger_r1) == 1, f"d-03 descarte: {challenger_r1}"
    assert "missing_cite_block" in challenger_r1[0].get("discarded_reason", ""), (
        f"d-03 descarte: {challenger_r1[0]}"
    )
