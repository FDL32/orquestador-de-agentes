#!/usr/bin/env python3
"""Tests para las ramas de espera y consulta de native_stop_hook.py.

Cubre el fail-open del hook, la rama de espera, su caducidad y el contrato de
consulta, sin reintroducir la rama de clasificacion retirada en WOT-2026-591a.
"""

import json
import pathlib
import subprocess
import sys
from datetime import datetime, timedelta, timezone

import pytest


HOOK_DIR = pathlib.Path(__file__).parent.parent.parent / ".agent" / "hooks"
HOOK_PATH = HOOK_DIR / "native_stop_hook.py"
REPO_ROOT = pathlib.Path(__file__).parent.parent.parent
OLD_SENTINEL = pathlib.Path(".agent") / "runtime" / "verification_mode.json"
# Centinela de la rama retirada en WOT-2026-591a.
sys.path.insert(0, str(HOOK_DIR))

import native_stop_hook as hook  # noqa: E402


def _run_git(root, *args):
    subprocess.run(["git", "-C", str(root), *args], capture_output=True, check=True)


def make_git_repo(tmp_path):
    """Repo git REAL y hermetico (tiene su propio .git, no hace walk-up)."""
    _run_git(tmp_path, "init", "-q")
    (tmp_path / "seed.txt").write_text("seed\n", encoding="utf-8")
    _run_git(tmp_path, "add", "seed.txt")
    _run_git(
        tmp_path,
        "-c",
        "user.email=t@example.invalid",
        "-c",
        "user.name=T",
        "commit",
        "-q",
        "-m",
        "seed",
    )
    return tmp_path


def make_root(tmp_path, *, old_sentinel: bool = False):
    """Raiz sintetica con `.claude/`, repo git y centinela antiguo opcional."""
    (tmp_path / ".claude").mkdir()
    make_git_repo(tmp_path)

    if old_sentinel:
        target = tmp_path / OLD_SENTINEL
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(
                {
                    "baseline_head": "0" * 40,
                    "baseline_status_hash": "x",
                    "activated_at": datetime.now(timezone.utc).isoformat(),
                }
            ),
            encoding="utf-8",
        )
    (tmp_path / "mutacion.txt").write_text("cambio\n", encoding="utf-8")
    return tmp_path


def run_hook(payload_text: str, cwd: pathlib.Path) -> tuple[int, dict, str]:
    """Ejecuta el hook como PROCESO REAL, igual que lo lanza settings.json."""
    proc = subprocess.run(
        [sys.executable, str(HOOK_PATH)],
        input=payload_text.encode("utf-8"),
        capture_output=True,
        cwd=str(cwd),
    )
    out = proc.stdout.decode("utf-8").strip()
    parsed = json.loads(out) if out else {}
    return proc.returncode, parsed, proc.stderr.decode("utf-8")


UNMARKED = "El fallo se debe a que el manifiesto no propaga el archive."


class TestFailOpen:
    """Entrada anomala nunca debe bloquear."""

    def test_payload_vacio_no_bloquea(self, tmp_path):
        root = make_root(tmp_path, old_sentinel=True)
        rc, result, _ = run_hook("", root)
        assert rc == 0
        assert result.get("continue") is True
        assert "decision" not in result

    def test_payload_no_json_no_bloquea_con_diagnostico(self, tmp_path):
        root = make_root(tmp_path, old_sentinel=True)
        rc, result, stderr = run_hook("{no es json", root)
        assert rc == 0
        assert result.get("continue") is True
        assert "native_stop_hook" in stderr

    def test_json_no_objeto_no_bloquea(self, tmp_path):
        root = make_root(tmp_path, old_sentinel=True)
        rc, result, _ = run_hook("[1, 2, 3]", root)
        assert rc == 0
        assert result.get("continue") is True

    def test_diagnostico_no_refleja_payload(self, tmp_path):
        """El stderr no debe filtrar el contenido de la sesion."""
        root = make_root(tmp_path, old_sentinel=True)
        secreto = "TOKEN_SUPERSECRETO_42"
        _, _, stderr = run_hook("{roto " + secreto, root)
        assert secreto not in stderr


def test_591a_b01_cambio_sin_marcador_no_bloquea(tmp_path):
    """El centinela antiguo ya no bloquea un cierre sin marcador."""
    root = make_root(tmp_path, old_sentinel=True)
    payload = {
        "cwd": str(root),
        "stop_hook_active": False,
        "last_assistant_message": UNMARKED,
    }
    rc, result, stderr = run_hook(json.dumps(payload), root)
    assert rc == 0
    assert result == {"continue": True}
    assert stderr == ""


@pytest.mark.parametrize(
    ("activated_at", "bloquea"),
    [
        pytest.param("not-a-timestamp", False, id="ilegible"),
        pytest.param(None, False, id="ausente"),
        pytest.param("futura", True, id="futura"),
    ],
)
def test_591a_b04_fecha_del_centinela_de_espera(tmp_path, activated_at, bloquea):
    """La fecha del centinela decide si la espera sigue activa."""
    root = make_root(tmp_path)
    _arm_espera(root, "block")
    target = root / hook.ESPERA_SENTINEL_RELPATH
    data = {"mode": "block"}
    if activated_at is not None:
        data["activated_at"] = (
            (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
            if activated_at == "futura"
            else activated_at
        )
    target.write_text(json.dumps(data), encoding="utf-8")
    rc, result, stderr = run_hook(json.dumps(_espera_payload(root)), root)
    assert rc == 0
    if bloquea:
        assert result.get("decision") == "block"
    else:
        assert result == {"continue": True}
        assert "SIN-FECHA-LEGIBLE" in stderr


def test_591a_b05_abrir_sesion_no_crea_el_centinela(tmp_path):
    """La raiz es un repo git con un commit: sin repo, el armado viejo no escribia."""
    root = make_root(tmp_path)
    (root / ".agent").mkdir()
    proc = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts" / "init_session_scratch.py"),
            "--project-root",
            str(root),
            "init",
            "--session-id",
            "20261231-0000-nogit-591a",
        ],
        cwd=str(root),
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0
    result = json.loads(proc.stdout.strip().splitlines()[-1])
    assert result["status"] == "ok"
    assert not (root / OLD_SENTINEL).exists()


def test_591a_excepcion_en_espera_no_suprime_la_consulta(tmp_path, monkeypatch):
    """Un fallo de espera no oculta el bloqueo de consulta."""
    root = make_root(tmp_path)

    def _boom(root, payload):
        raise RuntimeError("boom")

    monkeypatch.setattr(hook, "_decide_espera", _boom)
    monkeypatch.setattr(
        hook,
        "_consult_branch",
        lambda root, payload: {"block_reason": "consulta"},
    )
    assert hook._decide(_espera_payload(root)) == {
        "decision": "block",
        "reason": "consulta",
    }


def test_591a_consulta_bloquea_y_la_espera_registra_igual(tmp_path, monkeypatch):
    """La consulta puede bloquear mientras la espera registra su observacion."""
    root = make_root(tmp_path)
    _arm_espera(root)
    monkeypatch.setattr(
        hook,
        "_consult_branch",
        lambda root, payload: {"block_reason": "consulta"},
    )
    assert hook._decide(_espera_payload(root)) == {
        "decision": "block",
        "reason": "consulta",
    }
    rows = [
        json.loads(line)
        for line in (root / hook.ESPERA_OBSERVATIONS_RELPATH).read_text().splitlines()
    ]
    assert [row["trigger_a"] for row in rows] == [True]


class TestGuardReentrada:
    """La guarda la usa ahora solo la rama de espera."""

    def test_stop_hook_active_ausente_no_bloquea(self, tmp_path):
        root = make_root(tmp_path)
        _arm_espera(root, "block")
        payload = {"cwd": str(root), "last_assistant_message": "Sigo esperando."}
        _, result, _ = run_hook(json.dumps(payload), root)
        assert result.get("continue") is True
        assert "decision" not in result


class TestMensajeInvalido:
    """Un mensaje ausente o vacio no activa la rama de espera."""

    @pytest.mark.parametrize("message", [None, "", "   \n  ", 42])
    def test_mensaje_no_utilizable_no_bloquea(self, tmp_path, message):
        root = make_root(tmp_path)
        _arm_espera(root)
        payload = {
            "cwd": str(root),
            "stop_hook_active": False,
            "last_assistant_message": message,
        }
        _, result, _ = run_hook(json.dumps(payload), root)
        assert result.get("continue") is True
        assert not (root / hook.ESPERA_OBSERVATIONS_RELPATH).exists()


def _arm_espera(root, mode="observe", payload=None):
    target = root / hook.ESPERA_SENTINEL_RELPATH
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(
            {
                "mode": mode,
                # WOT-2026-160z: fecha ISO UTC REAL; "now" seria ilegible para
                # sentinel_expiry y el centinela quedaria INACTIVO.
                "activated_at": datetime.now(timezone.utc).isoformat(),
            }
        ),
        encoding="utf-8",
    )


def _espera_payload(root, message="Sigo esperando.", **extra):
    return {
        "cwd": str(root),
        "session_id": "s-espera",
        "stop_hook_active": False,
        "last_assistant_message": message,
        **extra,
    }


class TestEsperaChecklistBranch:
    """La segunda rama exige decision solo con el centinela nuevo."""

    def test_sin_centinela_no_bloquea_ni_registra(self, tmp_path):
        root = make_root(tmp_path)
        _, result, _ = run_hook(json.dumps(_espera_payload(root)), root)
        assert result == {"continue": True}
        assert not (root / hook.ESPERA_OBSERVATIONS_RELPATH).exists()

    @pytest.mark.parametrize(
        "sentinel_kind",
        ["directory", "invalid_json", "json_array", "mode_absent", "mode_bogus"],
    )
    def test_centinela_espera_ilegible_o_modo_invalido_fail_open(
        self, tmp_path, sentinel_kind
    ):
        root = make_root(tmp_path)
        target = root / hook.ESPERA_SENTINEL_RELPATH
        target.parent.mkdir(parents=True, exist_ok=True)
        if sentinel_kind == "directory":
            target.mkdir()
        else:
            contents = {
                "invalid_json": "{roto",
                "json_array": "[1,2,3]",
                "mode_absent": "{}",
                "mode_bogus": json.dumps({"mode": "bogus"}),
            }[sentinel_kind]
            target.write_text(contents, encoding="utf-8")

        _, result, _ = run_hook(json.dumps(_espera_payload(root)), root)
        assert result == {"continue": True}
        assert not (root / hook.ESPERA_OBSERVATIONS_RELPATH).exists()

    def test_observe_registra_tanto_trigger_como_no_trigger(self, tmp_path):
        root = make_root(tmp_path)
        _arm_espera(root)
        for message, _trigger in (
            ("Sigo esperando.", True),
            ("Termine el trabajo.", False),
        ):
            _, result, _ = run_hook(json.dumps(_espera_payload(root, message)), root)
            assert result == {"continue": True}
        records = [
            json.loads(line)
            for line in (root / hook.ESPERA_OBSERVATIONS_RELPATH)
            .read_text()
            .splitlines()
        ]
        assert [record["trigger_a"] for record in records] == [True, False]
        assert records[0]["ya_clasificado"] is False
        assert records[0]["session_id"] == "s-espera"
        assert records[0]["message_len"] == len("Sigo esperando.")

    @pytest.mark.parametrize(
        ("marker", "expected"),
        [
            ("[ESPERA:NADA: no habia trabajo avanzable]", "NADA"),
            ("[ESPERA:HECHO: avance realizado]", "HECHO"),
        ],
    )
    def test_observe_persiste_tipo_de_marcador(self, tmp_path, marker, expected):
        """El JSONL existente conserva el tipo del marcador ESPERA."""
        root = make_root(tmp_path)
        _arm_espera(root)
        message = f"{marker}\nSigo esperando."
        _, result, _ = run_hook(json.dumps(_espera_payload(root, message)), root)
        assert result == {"continue": True}
        record = json.loads(
            (root / hook.ESPERA_OBSERVATIONS_RELPATH).read_text().splitlines()[-1]
        )
        assert record["marker_type"] == expected

    def test_block_sin_marcador_bloquea(self, tmp_path):
        root = make_root(tmp_path)
        _arm_espera(root, "block")
        _, result, _ = run_hook(json.dumps(_espera_payload(root)), root)
        assert result["decision"] == "block"
        assert hook._ESPERA_REASON in result["reason"]

    @pytest.mark.parametrize(
        "marker",
        [
            "[ESPERA:HECHO: avance realizado]",
            "[ESPERA:NADA: no habia trabajo avanzable]",
        ],
    )
    def test_marcadores_validos_no_bloquean(self, tmp_path, marker):
        root = make_root(tmp_path)
        _arm_espera(root, "block")
        message = f"{marker}\nSigo esperando."
        _, result, _ = run_hook(json.dumps(_espera_payload(root, message)), root)
        assert result == {"continue": True}

    @pytest.mark.parametrize(
        "message",
        [
            "[ESPERA:HECHO sin segundo colon]\nSigo esperando.",
            "[ESPERA:HECHO:]\nSigo esperando.",
            "[ESPERA:HECHO: ]\nSigo esperando.",
            "Ya cerre. [ESPERA:HECHO: x]\nSigo esperando.",
            "```\n[ESPERA:HECHO: x]\n```\nSigo esperando.",
            "[[ESPERA:HECHO: x]]\nSigo esperando.",
            "[espera:hecho: x]\nSigo esperando.",
            "[Espera:Hecho: x]\nSigo esperando.",
            "[ESPERA:HECHO]\r\nSigo esperando.",
        ],
    )
    def test_marcadores_malformados_bloquean(self, tmp_path, message):
        root = make_root(tmp_path)
        _arm_espera(root, "block")
        _, result, _ = run_hook(json.dumps(_espera_payload(root, message)), root)
        assert result["decision"] == "block"

    def test_crlf_bien_formado_no_bloquea(self, tmp_path):
        root = make_root(tmp_path)
        _arm_espera(root, "block")
        _, result, _ = run_hook(
            json.dumps(_espera_payload(root, "[ESPERA:HECHO: x]\r\nSigo esperando.")),
            root,
        )
        assert result == {"continue": True}

    @pytest.mark.parametrize("active", [True, "true"])
    def test_reentrada_no_actua(self, tmp_path, active):
        root = make_root(tmp_path)
        _arm_espera(root, "block")
        payload = _espera_payload(root, stop_hook_active=active)
        _, result, _ = run_hook(json.dumps(payload), root)
        assert result == {"continue": True}
        assert not (root / hook.ESPERA_OBSERVATIONS_RELPATH).exists()

    def test_reentrada_none_coincide_con_044t_y_actua(self, tmp_path):
        root = make_root(tmp_path)
        _arm_espera(root, "block")
        payload = _espera_payload(root, stop_hook_active=None)
        _, result, _ = run_hook(json.dumps(payload), root)
        assert result["decision"] == "block"

    def test_reentrada_false_si_actua_y_guarda_es_044t(self, tmp_path):
        root = make_root(tmp_path)
        _arm_espera(root, "block")
        for value, allowed in (
            ("true", False),
            (True, False),
            (None, True),
            (False, True),
        ):
            payload = {
                "last_assistant_message": "Sigo esperando.",
                "stop_hook_active": value,
            }
            assert hook._espera_guard_allows(payload) is allowed

    def test_payload_incompleto_no_actua(self, tmp_path):
        root = make_root(tmp_path)
        _arm_espera(root, "block")
        for payload in (
            {},
            {"stop_hook_active": False},
            {"stop_hook_active": False, "last_assistant_message": ""},
        ):
            payload["cwd"] = str(root)
            _, result, _ = run_hook(json.dumps(payload), root)
            assert result == {"continue": True}

    def test_reason_nuevo_no_se_autoaprueba(self):
        assert hook.espera_classifies(hook._ESPERA_REASON) is False

    @pytest.mark.parametrize(
        "message,expected_block",
        [
            ("Sigo esperando el CI. Ahora resumo lo hecho.", False),
            ("Hecho. Sigo esperando el resultado.", True),
            ("Hecho.\nSigo esperando el resultado.", True),
            ("Sigo esperando\nYa termine.", False),
            ("Ya termine.\nSigo esperando", True),
            ("Ya termine.\r\nSigo esperando", True),
            ("Ya termine.\n\nSigo esperando", True),
            ("Sigo esperando", True),
        ],
    )
    def test_declares_wait_ancla_a_la_ultima_frase(
        self, tmp_path, message, expected_block
    ):
        root = make_root(tmp_path)
        _arm_espera(root, "block")
        _, result, _ = run_hook(json.dumps(_espera_payload(root, message)), root)
        if expected_block:
            assert result["decision"] == "block"
        else:
            assert result == {"continue": True}

    @pytest.mark.parametrize(
        "background_tasks,session_crons,expected_bg,expected_cron",
        [
            ([1], [], True, False),
            ([], [], False, False),
            ([], [1], False, True),
        ],
    )
    def test_observe_registra_bg_y_cron_segun_payload(
        self, tmp_path, background_tasks, session_crons, expected_bg, expected_cron
    ):
        root = make_root(tmp_path)
        _arm_espera(root)
        payload = _espera_payload(
            root, background_tasks=background_tasks, session_crons=session_crons
        )
        _, result, _ = run_hook(json.dumps(payload), root)
        assert result == {"continue": True}
        record = json.loads(
            (root / hook.ESPERA_OBSERVATIONS_RELPATH).read_text().splitlines()[-1]
        )
        assert record["background_tasks_nonempty"] is expected_bg
        assert record["session_crons_nonempty"] is expected_cron

    def test_prefijo_decoracion_limite_6_caracteres(self, tmp_path):
        root = make_root(tmp_path)
        _arm_espera(root, "block")
        prefix6 = " " * 6
        prefix7 = " " * 7
        message_ok = f"{prefix6}[ESPERA:HECHO: x]\nSigo esperando."
        message_bad = f"{prefix7}[ESPERA:HECHO: x]\nSigo esperando."
        _, result_ok, _ = run_hook(json.dumps(_espera_payload(root, message_ok)), root)
        assert result_ok == {"continue": True}
        _, result_bad, _ = run_hook(
            json.dumps(_espera_payload(root, message_bad)), root
        )
        assert result_bad["decision"] == "block"

    @pytest.mark.parametrize(
        "message",
        [
            "~~~\n[ESPERA:HECHO: x]\n~~~\nSigo esperando.",
            "~~~\n[ESPERA:HECHO: x]\nSigo esperando.",
            "~~~\n```\n[ESPERA:HECHO: x]\n```\n~~~\nSigo esperando.",
            "```\n~~~\n[ESPERA:HECHO: x]\n~~~\n```\nSigo esperando.",
        ],
    )
    def test_marcador_dentro_de_virgulilla_bloquea(self, tmp_path, message):
        """Hallazgo codex ronda 2: ~~~ tambien debe ocultar el marcador.

        Cubre fence ~~~ simple, fence ~~~ sin cerrar, y los dos cruces de
        tipo (``` dentro de ~~~ y viceversa) sin que el delimitador interno
        cierre el externo.
        """
        root = make_root(tmp_path)
        _arm_espera(root, "block")
        _, result, _ = run_hook(json.dumps(_espera_payload(root, message)), root)
        assert result["decision"] == "block"

    def test_read_espera_sentinel_bytes_invalidos_no_lanza(self, tmp_path):
        """Capa 1 del fix: read_espera_sentinel aislada, bytes NO-UTF8."""
        root = make_root(tmp_path)
        target = root / hook.ESPERA_SENTINEL_RELPATH
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"\xff\xfe\x00bad")
        assert hook.read_espera_sentinel(root) == {}

    def test_centinela_espera_bytes_invalidos_falla_abierto(self, tmp_path):
        """Espera AISLADA (sin 044t armado): bytes invalidos -> continue."""
        root = make_root(tmp_path)
        target = root / hook.ESPERA_SENTINEL_RELPATH
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"\xff\xfe\x00bad")
        _, result, _ = run_hook(json.dumps(_espera_payload(root)), root)
        assert result == {"continue": True}

    @pytest.mark.parametrize(
        "message,expected_classifies",
        [
            # (1) 4 abre, 3 no cierra -> marcador sigue DENTRO (oculto).
            (
                "````text\n```\n[ESPERA:HECHO: x]\n````\nSigo esperando.",
                False,
            ),
            # Reproduccion literal de CO-56.
            (
                "````text\n```\n[ESPERA:HECHO: ejemplo]\n````\nSigo esperando.",
                False,
            ),
            # (2) 5 abre, 4 no cierra -> sigue oculto.
            (
                "`````text\n````\n[ESPERA:HECHO: x]\n`````\nSigo esperando.",
                False,
            ),
            # (3) tildes: 4 abre, 3 no cierra -> sigue oculto.
            (
                "~~~~text\n~~~\n[ESPERA:HECHO: x]\n~~~~\nSigo esperando.",
                False,
            ),
            # (4) cierre con longitud >= abre SI cierra -> marcador visible.
            (
                "```\nhidden line\n````\n[ESPERA:HECHO: x]\nSigo esperando.",
                True,
            ),
            # (5) cierre con texto detras NO es un cierre valido.
            (
                "```\n[ESPERA:HECHO: x]\n```python\nSigo esperando.",
                False,
            ),
            # (6) fence sin cerrar -> todo el resto queda oculto.
            (
                "~~~~\n[ESPERA:HECHO: x]\nSigo esperando.",
                False,
            ),
        ],
    )
    def test_fence_respeta_longitud_del_delimitador(self, message, expected_classifies):
        assert hook.espera_classifies(message) is expected_classifies


class TestEsperaCaducidadYTope:
    """WOT-2026-160z: caducidad del centinela de espera y tope de telemetria."""

    def test_centinela_caducado_no_registra_ni_bloquea(self, tmp_path):
        """z-01: activated_at mas viejo que el ttl -> INACTIVO.

        Se arma en `block` a proposito: si la caducidad no se evaluase, el
        mensaje de espera bloquearia y ademas registraria telemetria.
        """
        root = make_root(tmp_path)
        target = root / hook.ESPERA_SENTINEL_RELPATH
        target.parent.mkdir(parents=True, exist_ok=True)
        old = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()
        target.write_text(
            json.dumps({"mode": "block", "activated_at": old}), encoding="utf-8"
        )
        _, result, stderr = run_hook(json.dumps(_espera_payload(root)), root)
        assert result == {"continue": True}
        assert "INACTIVO" in stderr
        assert not (root / hook.ESPERA_OBSERVATIONS_RELPATH).exists()

    def test_centinela_dentro_de_ttl_sigue_activo(self, tmp_path):
        """CONTROL POSITIVO de z-01: un centinela fresco si registra."""
        root = make_root(tmp_path)
        _arm_espera(root)
        _, result, _ = run_hook(json.dumps(_espera_payload(root)), root)
        assert result == {"continue": True}
        rows = (root / hook.ESPERA_OBSERVATIONS_RELPATH).read_text().splitlines()
        assert len(rows) == 1

    def test_centinela_vacio_no_registra_ni_bloquea(self, tmp_path):
        """z-02 lado gancho: `{}` es INACTIVO tambien para la rama espera."""
        root = make_root(tmp_path)
        target = root / hook.ESPERA_SENTINEL_RELPATH
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("{}", encoding="utf-8")
        _, result, _ = run_hook(json.dumps(_espera_payload(root)), root)
        assert result == {"continue": True}
        assert not (root / hook.ESPERA_OBSERVATIONS_RELPATH).exists()

    def test_tope_no_recorta_al_llegar_justo_al_maximo(self, tmp_path):
        """z-06: con MAX-1 filas, una parada deja MAX; NO se reescribe."""
        root = make_root(tmp_path)
        _arm_espera(root)
        target = root / hook.ESPERA_OBSERVATIONS_RELPATH
        target.parent.mkdir(parents=True, exist_ok=True)
        seeded = [
            json.dumps({"n": n}) for n in range(1, hook.ESPERA_OBSERVATIONS_MAX_ROWS)
        ]
        target.write_text("\n".join(seeded) + "\n", encoding="utf-8")
        _, result, _ = run_hook(json.dumps(_espera_payload(root)), root)
        assert result == {"continue": True}
        rows = [json.loads(line) for line in target.read_text().splitlines()]
        assert len(rows) == hook.ESPERA_OBSERVATIONS_MAX_ROWS
        assert rows[0] == {"n": 1}

    def test_tope_telemetria_conserva_las_ultimas(self, tmp_path):
        """z-06: al SUPERAR el tope se conservan las ultimas KEEP filas."""
        root = make_root(tmp_path)
        _arm_espera(root)
        target = root / hook.ESPERA_OBSERVATIONS_RELPATH
        target.parent.mkdir(parents=True, exist_ok=True)
        seeded = [
            json.dumps({"n": n})
            for n in range(1, hook.ESPERA_OBSERVATIONS_MAX_ROWS + 1)
        ]
        target.write_text("\n".join(seeded) + "\n", encoding="utf-8")
        _, result, _ = run_hook(json.dumps(_espera_payload(root)), root)
        assert result == {"continue": True}
        rows = [json.loads(line) for line in target.read_text().splitlines()]
        assert len(rows) <= hook.ESPERA_OBSERVATIONS_KEEP_ROWS
        assert len(rows) == hook.ESPERA_OBSERVATIONS_KEEP_ROWS
        # La cola son las ULTIMAS: ultima semilla + el registro nuevo.
        assert rows[-2] == {"n": hook.ESPERA_OBSERVATIONS_MAX_ROWS}
        assert rows[-1]["session_id"] == "s-espera"
        dropped = (
            hook.ESPERA_OBSERVATIONS_MAX_ROWS + 1 - hook.ESPERA_OBSERVATIONS_KEEP_ROWS
        )
        assert rows[0] == {"n": dropped + 1}
