"""Contrato del recolector de estado de sesion (session-hop).

Lo que estos tests fijan:

- El script **RECOLECTA, no juzga**: su salida no contiene ningun termino de veredicto.
  La lista es CERRADA a proposito -- una lista abierta ("ninguna palabra de juicio") no
  seria testeable de forma reproducible, y por tanto tampoco seria un contrato. Mismo
  patron que `test_backlog_reconcile.py::test_041f_divergences_reach_findings_and_carry_no_verdict`.
- El **contrato de fallo**: con arbol sucio o suite stale sigue en rc=0 y lo REPORTA.
  `rc != 0` queda reservado a fallo del propio recolector.
- La **paridad prompt<->skill** (X-09): la skill es puntero, el prompt gobierna.
"""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest


MOTOR_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = MOTOR_ROOT / "scripts" / "collect_session_state.py"
PROMPT = MOTOR_ROOT / "prompts" / "session_hop.md"
SKILL = MOTOR_ROOT / "skills" / "session-hop" / "SKILL.md"
COMMAND = MOTOR_ROOT / ".claude" / "commands" / "session-hop.md"


def _mkdest(root: Path) -> Path:
    (root / ".agent" / "collaboration" / "backlog_inbox").mkdir(
        parents=True, exist_ok=True
    )
    (root / "orchestrator_pipeline" / "flight_plans" / "queued").mkdir(
        parents=True, exist_ok=True
    )
    return root


def _run(dest: Path, *extra: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--project-root", str(dest), *extra],
        capture_output=True,
        text=True,
        check=False,
        encoding="utf-8",
        errors="replace",
        timeout=300,
    )


def _seeded_subject() -> str:
    """Asunto sembrado: lleva TODOS los terminos de `FORBIDDEN_VERDICTS`.

    Se calcula desde la lista viva para que anadir un termino no deje el control
    positivo sin sembrar. Solo ASCII sin comillas ni barras: aparece IDENTICO en
    markdown y en JSON, y `str.replace` lo quita sin depender del escapado.
    """
    from scripts.collect_session_state import FORBIDDEN_VERDICTS

    return "WOT-2026-143d asunto sembrado " + " ".join(FORBIDDEN_VERDICTS)


def _git_repo(root: Path, subject: str | None = None) -> Path:
    """Repo git PROPIO con `origin/main` fijado en el commit base.

    Con `subject`, deja ademas UN commit sin publicar (`origin/main..HEAD`) con ese
    asunto: es lo que `collect_repo` vuelca en `unpushed` y `receipts`.

    Hace falta tambien para el destino: el `tmp_path` de la corrida vive DENTRO del
    worktree, asi que `git -C <destino>` sin repo propio resuelve al repo del motor
    y filtra SU log. Aislar solo el motor no basta.
    """
    root.mkdir(parents=True, exist_ok=True)

    def git(*args: str) -> None:
        subprocess.run(
            [
                "git",
                "-C",
                str(root),
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@example.invalid",
                "-c",
                "commit.gpgsign=false",
                *args,
            ],
            check=True,
            capture_output=True,
            text=True,
        )

    git("init", "-q")
    git("commit", "--allow-empty", "-q", "--no-verify", "-m", "base")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    if subject:
        git("commit", "--allow-empty", "-q", "--no-verify", "-m", subject)
    return root


def _mk_seeded_pair(tmp_path: Path, name: str) -> tuple[Path, Path]:
    """(motor, destino) sinteticos, cada uno con el asunto sembrado sin publicar."""
    subject = _seeded_subject()
    motor = _git_repo(tmp_path / f"{name}_motor", subject)
    dest = _mkdest(_git_repo(tmp_path / f"{name}_dest", subject))
    return motor, dest


def _verdicts_in(blob: str) -> list[str]:
    """Terminos de `FORBIDDEN_VERDICTS` presentes en `blob` (sin distinguir caso)."""
    from scripts.collect_session_state import FORBIDDEN_VERDICTS

    upper = blob.upper()
    return [v for v in FORBIDDEN_VERDICTS if v.upper() in upper]


def test_089p_m10_lista_de_veredictos_coincide_con_copia_literal():
    """La lista cerrada se compara contra una copia independiente del test."""
    from scripts.collect_session_state import FORBIDDEN_VERDICTS

    expected = (
        "APTO_AUTONOMO",
        "REQUIERE_HUMANO",
        "DISENO_PRIMERO",
        "LIKELY_DONE",
        "LIKELY_PENDING",
        "NEEDS_HUMAN_VERIFY",
        "APROBADO",
        "CAMBIOS NECESARIOS",
        "LISTO",
        "BLOQUEANTE",
    )
    assert expected == FORBIDDEN_VERDICTS


def _scrub_seed(blob: str) -> str:
    """Quita SOLO la cadena exacta del asunto sembrado; el resto sigue escaneado."""
    return blob.replace(_seeded_subject(), "")


def test_las_cuatro_piezas_existen(tmp_path):
    """D1+D5: sin el command, `/session-hop` no seria invocable como sus vecinos."""
    for piece in (SCRIPT, PROMPT, SKILL, COMMAND):
        assert piece.exists(), f"pieza ausente: {piece}"


def test_recolector_no_emite_veredictos(tmp_path):
    """DoD(b): el script RECOLECTA, el agente juzga.

    Lista CERRADA de terminos, al modo del precedente en test_backlog_reconcile.py.
    Si el recolector empezara a clasificar, se convertiria en el juez que audita su
    propia recoleccion -- falso verde estructural.
    """
    # Motor y destino SINTETICOS con un commit sin publicar cuyo asunto lleva todos
    # los terminos: el log del repo real (que cambia con cada commit) ya no decide
    # el resultado. El asunto sembrado es el unico texto que se descuenta.
    motor, dest = _mk_seeded_pair(tmp_path, "d1")

    # LAS DOS RAMAS DE SALIDA, y el orden importa: markdown es el DEFECTO -- la que
    # un agente lee de verdad. La primera version de este test solo cubria `--json`
    # y su mutation-verify SOBREVIVIO (se inyecto "VEREDICTO: APROBADO" en
    # `render_markdown` y el test siguio verde). Un test que no ALCANZA la rama que
    # muta no clasifica nada: es el falso verde que el propio contrato persigue.
    for extra in ([], ["--json"]):
        proc = _run(dest, "--motor-root", str(motor), *extra)
        assert proc.returncode == 0, proc.stderr

        rama = "json" if extra else "markdown"
        leaked = _verdicts_in(_scrub_seed(proc.stdout))
        assert not leaked, f"veredicto filtrado en la salida ({rama}): {leaked}"


def test_143d_el_escaneo_ve_el_asunto_sembrado_y_sigue_detectando(tmp_path):
    """Control positivo de `test_recolector_no_emite_veredictos` (WOT-2026-143d).

    El defecto original: el escaneo leia el log REAL del motor, y un asunto de commit
    legitimo con la palabra `BLOQUEANTE` lo ponia rojo sin que el recolector juzgara.
    Quitar solo el asunto exacto tiene el riesgo inverso -- un escaneo que ya no
    puede ver nada --, asi que se demuestran las tres cosas a la vez:

    1. la salida CRUDA contiene cada termino (el escaneo antiguo seria rojo),
    2. con el asunto sembrado quitado no queda NINGUNO,
    3. un veredicto anadido DESPUES sigue detectandose.
    """
    from scripts.collect_session_state import FORBIDDEN_VERDICTS

    motor, dest = _mk_seeded_pair(tmp_path, "d143")
    proc = _run(dest, "--motor-root", str(motor), "--json")
    assert proc.returncode == 0, proc.stderr

    # el recolector VIO el commit sembrado en ambos repos (no es un no-op por fixture)
    repos = {r["role"]: r for r in json.loads(proc.stdout)["repos"]}
    for role in ("repo_motor", "repo_destino"):
        assert repos[role]["unpushed_count"] == 1, repos[role]

    # (1) cruda: cada termino de la lista cerrada llega a la salida
    assert _verdicts_in(proc.stdout) == list(FORBIDDEN_VERDICTS)
    # (2) con el scrub exacto no queda ninguno
    scrubbed = _scrub_seed(proc.stdout)
    assert _verdicts_in(scrubbed) == []
    # (3) el scrub no ciega el escaneo: un veredicto inyectado sigue saltando
    assert _verdicts_in(scrubbed + "\nVEREDICTO: APROBADO\n") == ["APROBADO"]


def test_contrato_de_fallo_arbol_no_sano_sigue_rc0(tmp_path):
    """DoD(a-bis): un destino sin git ni gates verdes NO tumba al recolector.

    Es el caso que MAS importa: un recolector que se cae cuando el arbol no esta sano
    es inutil justo cuando hace falta. Los hechos adversos se REPORTAN, no se lanzan.
    """
    dest = _mkdest(tmp_path / "sin_git")  # no es repo git: git fallara dentro
    proc = _run(dest)
    assert proc.returncode == 0, f"el recolector no debe caerse: {proc.stderr}"
    assert "ESTADO MEDIDO" in proc.stdout


def test_rc_distinto_de_cero_solo_por_fallo_del_recolector(tmp_path):
    """rc!=0 se reserva a fallo PROPIO (ruta irresoluble), nunca a un hallazgo."""
    proc = _run(tmp_path / "no_existe_este_destino")
    assert proc.returncode == 2
    assert "no existe" in (proc.stderr or "").lower()


def test_estado_va_etiquetado_como_snapshot_fechado(tmp_path):
    """DoD(g): el estado es EVIDENCIA FECHADA, jamas criterio.

    Sin la etiqueta, el consumidor copia el numero y nace la premisa falsa heredada
    que esta herramienta existe para evitar.
    """
    dest = _mkdest(tmp_path / "d2")
    proc = _run(dest)
    assert proc.returncode == 0
    assert "snapshot" in proc.stdout.lower()
    assert "no criterio" in proc.stdout.lower()


def _mk_link(dest: Path, motor: Path = MOTOR_ROOT) -> None:
    cfg = dest / ".agent" / "config"
    cfg.mkdir(parents=True, exist_ok=True)
    (cfg / "motor_destination_link.json").write_text(
        json.dumps({"motor_root": str(motor)}), encoding="utf-8"
    )


def _mk_events(dest: Path, lines: list[dict]) -> Path:
    ens = dest / ".agent" / "runtime" / "ensemble"
    ens.mkdir(parents=True, exist_ok=True)
    path = ens / "fallback_events.jsonl"
    path.write_text("".join(json.dumps(e) + "\n" for e in lines), encoding="utf-8")
    return path


def _quota_event(
    profile: str = "challenger_nan_qwen", backend: str = "nan_api"
) -> dict:
    return {
        "failure_class": "quota_exhausted",
        "failed_backend": backend,
        "failed_profile": profile,
        "ts": datetime.now(timezone.utc).isoformat(),
        "failure_detail": "quota exceeded (account limit)",
    }


def _persistence_event(
    failure_class: str = "network_timeout",
    backend: str = "nan_api",
    profile: str = "challenger_nan_qwen",
    when: datetime | None = None,
    detail: str = "network timeout",
) -> dict:
    """Construye un evento de fallback para los casos de persistencia."""
    return {
        "failure_class": failure_class,
        "failed_backend": backend,
        "failed_profile": profile,
        "ts": (when or datetime.now(timezone.utc)).isoformat(),
        "failure_detail": detail,
    }


def _persistence_block(markdown: str) -> str:
    """Devuelve solo la sub-sección de persistencia del markdown."""
    start = markdown.index("#### Persistencia")
    end = markdown.find("\n### ", start + 1)
    return markdown[start:] if end == -1 else markdown[start:end]


def _run_persistence(
    tmp_path: Path, lines: list[dict], *extra: str
) -> subprocess.CompletedProcess:
    """Ejecuta el recolector con un destino enlazado y eventos controlados."""
    dest = _mkdest(tmp_path / "persistencia")
    _mk_link(dest)
    _mk_events(dest, lines)
    return _run(dest, *extra)


def test_089p_m01_tres_eventos_debil_misma_clase_declaran_baja(tmp_path):
    """Tres fallos débiles iguales del backend producen una línea de persistencia."""
    proc = _run_persistence(
        tmp_path,
        [_persistence_event(profile=f"profile-{idx}") for idx in range(3)],
    )

    assert proc.returncode == 0, proc.stderr
    block = _persistence_block(proc.stdout)
    assert "backend `nan_api`" in block
    assert "network_timeout" in block
    assert "posible baja de servicio" in block
    assert "3 evento(s)" in block


def test_089p_m02_un_evento_debil_es_informativo(tmp_path):
    """Un fallo débil aislado no alcanza el umbral de persistencia."""
    proc = _run_persistence(tmp_path, [_persistence_event()])

    assert proc.returncode == 0, proc.stderr
    block = _persistence_block(proc.stdout)
    assert "evento aislado (informativo)" in block
    assert "posible baja de servicio" not in block
    assert "backend `nan_api`" in block


@pytest.mark.parametrize("failure_class", ["quota_exhausted", "model_unavailable"])
def test_089p_m03_un_evento_fuerte_declara_baja(tmp_path, failure_class):
    """Una clase fuerte produce la etiqueta aunque solo exista un evento."""
    proc = _run_persistence(
        tmp_path,
        [_persistence_event(failure_class=failure_class)],
    )

    assert proc.returncode == 0, proc.stderr
    block = _persistence_block(proc.stdout)
    assert f"clase `{failure_class}`" in block
    assert "posible baja de servicio" in block
    assert "1 evento(s)" in block


def test_089p_m05_las_clases_no_se_suman(tmp_path):
    """Eventos débiles de clases distintas no comparten el umbral."""
    proc = _run_persistence(
        tmp_path,
        [
            _persistence_event(profile="network-1"),
            _persistence_event(profile="network-2"),
            _persistence_event(
                failure_class="unknown", profile="unknown-1", detail="unknown"
            ),
        ],
    )

    assert proc.returncode == 0, proc.stderr
    block = _persistence_block(proc.stdout)
    assert "posible baja de servicio" not in block
    assert block.count("evento aislado (informativo)") == 2


def test_089p_m06_eventos_fuera_de_ventana_no_cuentan(tmp_path):
    """La ventana excluye tanto clases débiles como fuertes antiguas."""
    old = datetime.now(timezone.utc) - timedelta(hours=49)
    proc = _run_persistence(
        tmp_path,
        [_persistence_event(when=old, profile=f"network-{idx}") for idx in range(3)]
        + [_persistence_event("quota_exhausted", when=old)],
    )

    assert proc.returncode == 0, proc.stderr
    block = _persistence_block(proc.stdout)
    assert "posible baja de servicio" not in block
    assert "evento aislado (informativo)" not in block

    fresh_proc = _run_persistence(
        tmp_path / "fresh",
        [_persistence_event(profile=f"network-{idx}") for idx in range(3)]
        + [_persistence_event("quota_exhausted")],
    )
    fresh_block = _persistence_block(fresh_proc.stdout)
    assert fresh_block.count("posible baja de servicio") == 2


def test_089p_m07_universo_declara_n_y_m_y_no_barrido(tmp_path):
    """La sub-sección imprime sus parámetros y el alcance no activo."""
    proc = _run_persistence(tmp_path, [_persistence_event()])

    assert proc.returncode == 0, proc.stderr
    block = _persistence_block(proc.stdout)
    assert "N=3" in block
    assert "M=48" in block
    assert "no es un barrido activo de cuota" in block


def test_089p_m08_flags_cambian_umbral_y_ventana(tmp_path):
    """Los dos flags alteran el cálculo y la línea de universo."""
    threshold_lines = [_persistence_event(profile=f"profile-{idx}") for idx in range(2)]
    default = _run_persistence(tmp_path / "threshold-default", threshold_lines)
    changed = _run_persistence(
        tmp_path / "threshold-changed", threshold_lines, "--persist-min-events", "2"
    )
    assert "posible baja de servicio" not in _persistence_block(default.stdout)
    changed_block = _persistence_block(changed.stdout)
    assert "posible baja de servicio" in changed_block
    assert "N=2" in changed_block

    thirty_hours_ago = datetime.now(timezone.utc) - timedelta(hours=30)
    window_lines = [
        _persistence_event(when=thirty_hours_ago, profile=f"profile-{idx}")
        for idx in range(3)
    ]
    default_window = _run_persistence(tmp_path / "window-default", window_lines)
    narrow_window = _run_persistence(
        tmp_path / "window-narrow", window_lines, "--persist-window-h", "24"
    )
    assert "posible baja de servicio" in _persistence_block(default_window.stdout)
    narrow_block = _persistence_block(narrow_window.stdout)
    assert "posible baja de servicio" not in narrow_block
    assert "evento aislado (informativo)" not in narrow_block
    assert "M=24" in narrow_block


def test_089p_m11_json_expone_persistencia_y_parametros(tmp_path):
    """El JSON conserva las claves existentes y añade valores concretos."""
    proc = _run_persistence(
        tmp_path,
        [_persistence_event(profile=f"profile-{idx}") for idx in range(3)],
        "--json",
    )

    assert proc.returncode == 0, proc.stderr
    quarantine = json.loads(proc.stdout)["quarantine"]
    existing = {
        "command",
        "exit_code",
        "by_backend",
        "by_profile",
        "cause",
        "status",
        "events",
        "skipped",
        "source_present",
        "source_sha256",
        "last_event_ts",
        "disk",
    }
    assert existing <= quarantine.keys()
    assert quarantine["persistence"] == [
        {
            "backend": "nan_api",
            "failure_class": "network_timeout",
            "count": 3,
            "label": "posible baja de servicio",
        }
    ]
    assert quarantine["persistence_params"] == {"min_events": 3, "window_h": 48}


def test_089p_m15_ejecucion_fria_aislada_y_control_sin_fuente(tmp_path):
    """La ruta de script aislada emite persistencia y conserva rc cero sin fuente."""
    dest = _mkdest(tmp_path / "cold-dest")
    _mk_link(dest)
    _mk_events(
        dest,
        [_persistence_event(profile=f"profile-{idx}") for idx in range(3)],
    )
    command = [
        sys.executable,
        "-I",
        str(SCRIPT),
        "--project-root",
        str(dest),
        "--motor-root",
        str(MOTOR_ROOT),
    ]
    proc = subprocess.run(
        command,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
        encoding="utf-8",
        errors="replace",
        timeout=300,
    )

    assert proc.returncode == 0, proc.stderr
    block = _persistence_block(proc.stdout)
    assert block.count("posible baja de servicio") == 1

    empty_dest = _mkdest(tmp_path / "cold-empty-dest")
    _mk_link(empty_dest)
    empty_proc = subprocess.run(
        [
            *command[:3],
            "--project-root",
            str(empty_dest),
            "--motor-root",
            str(MOTOR_ROOT),
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
        encoding="utf-8",
        errors="replace",
        timeout=300,
    )
    assert empty_proc.returncode == 0, empty_proc.stderr
    empty_block = _persistence_block(empty_proc.stdout)
    assert "posible baja de servicio" not in empty_block
    assert "evento aislado (informativo)" not in empty_block


def test_089p_m17_agrupa_por_backend_y_no_globalmente(tmp_path):
    """El bucket usa failed_backend, no failed_profile ni el total global."""
    same_backend = _run_persistence(
        tmp_path / "same-backend",
        [_persistence_event(profile=f"profile-{idx}") for idx in range(3)],
    )
    assert "posible baja de servicio" in _persistence_block(same_backend.stdout)

    different_backends = _run_persistence(
        tmp_path / "different-backends",
        [
            _persistence_event(backend=f"backend-{idx}", profile=f"profile-{idx}")
            for idx in range(3)
        ],
    )
    different_block = _persistence_block(different_backends.stdout)
    assert "posible baja de servicio" not in different_block
    assert different_block.count("evento aislado (informativo)") == 3


@pytest.mark.parametrize("failure_class", ["sin_acceso", "proveedor_caido"])
def test_089p_m18_clases_adicionales_son_debiles(tmp_path, failure_class):
    """Las clases posteriores a la taxonomía original siguen siendo débiles."""
    proc = _run_persistence(
        tmp_path,
        [_persistence_event(failure_class=failure_class)],
    )

    assert proc.returncode == 0, proc.stderr
    block = _persistence_block(proc.stdout)
    assert "evento aislado (informativo)" in block
    assert "posible baja de servicio" not in block


def test_089p_m19_normaliza_z_y_omite_timestamps_invalidos(tmp_path):
    """Un sufijo Z se acepta; timestamps inválidos o ausentes no cuentan."""
    now = datetime.now(timezone.utc)
    valid = (now - timedelta(minutes=5)).isoformat().replace("+00:00", "Z")
    lines = [
        _persistence_event(profile=f"valid-{idx}", when=now - timedelta(minutes=idx))
        for idx in range(3)
    ]
    for event in lines:
        event["ts"] = valid
    malformed = _persistence_event(profile="malformed")
    malformed["ts"] = "not-an-iso-timestamp"
    absent = _persistence_event(profile="absent")
    del absent["ts"]

    proc = _run_persistence(tmp_path, [*lines, malformed, absent])

    assert proc.returncode == 0, proc.stderr
    block = _persistence_block(proc.stdout)
    assert "posible baja de servicio" in block
    assert "3 evento(s)" in block
    assert "5 evento(s)" not in block


def test_089p_m20_no_imprime_failure_detail(tmp_path):
    """La persistencia solo expone backend, clase, conteo y etiqueta."""
    sentinel = "org-centinela-089p"
    proc = _run_persistence(
        tmp_path,
        [
            _persistence_event(profile=f"profile-{idx}", detail=sentinel)
            for idx in range(3)
        ],
        "--json",
    )

    assert proc.returncode == 0, proc.stderr
    report = json.loads(proc.stdout)
    assert sentinel not in _persistence_block(
        _run_persistence(
            tmp_path / "markdown",
            [
                _persistence_event(profile=f"profile-{idx}", detail=sentinel)
                for idx in range(3)
            ],
        ).stdout
    )
    assert sentinel not in json.dumps(report["quarantine"]["persistence"])


def test_089p_m21_orden_determinista_markdown_y_json(tmp_path):
    """La salida ordena por backend y después por clase, sin depender de siembra."""
    lines = [
        _persistence_event(
            failure_class="network_timeout",
            backend="z_backend",
            profile="z-network",
        ),
        _persistence_event(
            failure_class="quota_exhausted",
            backend="z_backend",
            profile="z-quota",
        ),
        _persistence_event(
            failure_class="network_timeout",
            backend="a_backend",
            profile="a-network",
        ),
        _persistence_event(
            failure_class="quota_exhausted",
            backend="a_backend",
            profile="a-quota",
        ),
    ]
    first = _run_persistence(tmp_path / "inverse", list(reversed(lines)))
    second = _run_persistence(tmp_path / "direct", lines, "--json")

    first_block = _persistence_block(first.stdout)
    markdown_keys = [
        (
            line.split("backend `", 1)[1].split("`", 1)[0],
            line.split("clase `", 1)[1].split("`", 1)[0],
        )
        for line in first_block.splitlines()
        if "backend `" in line and "clase `" in line
    ]
    expected = [
        ("a_backend", "network_timeout"),
        ("a_backend", "quota_exhausted"),
        ("z_backend", "network_timeout"),
        ("z_backend", "quota_exhausted"),
    ]
    assert markdown_keys == expected
    payload_keys = [
        (entry["backend"], entry["failure_class"])
        for entry in json.loads(second.stdout)["quarantine"]["persistence"]
    ]
    assert payload_keys == expected


def test_085a_cuarentena_vigente_se_declara(tmp_path):
    """D1: la cuarentena vigente se declara EN MEMORIA, jamas via `--sync`."""
    dest = _mkdest(tmp_path / "q_vigente")
    _mk_link(dest)
    _mk_events(dest, [_quota_event()])

    proc = _run(dest, "--json")
    assert proc.returncode == 0, proc.stderr
    q = json.loads(proc.stdout)["quarantine"]
    assert "challenger_nan_qwen" in q["by_profile"], q
    expires_at = q["by_profile"]["challenger_nan_qwen"]["expires_at"]
    assert expires_at

    md = _run(dest).stdout
    assert "challenger_nan_qwen" in md
    assert expires_at in md

    # D1: NUNCA se escribe `backend_quarantine.json` (jamas se invoca --sync).
    assert not (
        dest / ".agent" / "runtime" / "ensemble" / "backend_quarantine.json"
    ).exists()


def test_085a_sin_evento_no_se_declara(tmp_path):
    """D2: sin eventos, no hay cuarentena y se declara "fuente vacia"."""
    dest = _mkdest(tmp_path / "q_sin_evento")
    _mk_link(dest)
    _mk_events(dest, [])

    proc = _run(dest)
    assert proc.returncode == 0, proc.stderr
    assert "fuente vacia (0 eventos)" in proc.stdout
    assert "challenger_nan_qwen" not in proc.stdout
    assert "no medido" not in proc.stdout


def test_085a_fuente_ausente_declara_cero_eventos(tmp_path):
    """D3: sin fichero fuente = 0 eventos (medicion valida), NO "no medido"."""
    dest = _mkdest(tmp_path / "q_ausente")
    _mk_link(dest)

    proc = _run(dest)
    assert proc.returncode == 0, proc.stderr
    assert "fuente vacia (0 eventos)" in proc.stdout
    assert "no medido" not in proc.stdout
    block = _persistence_block(proc.stdout)
    assert "backend `" not in block
    assert "posible baja de servicio" not in block
    assert "evento aislado (informativo)" not in block


def test_085a_subprocess_falla_declara_no_medido(tmp_path, monkeypatch):
    """D3: rc!=0 se declara "no medido", texto DISTINTO de "fuente vacia"."""
    import scripts.collect_session_state as css

    monkeypatch.setattr(
        css,
        "_run",
        lambda *a, **k: {
            "command": "x",
            "exit_code": 3,
            "stdout": "",
            "stderr": "boom",
        },
    )
    q = css.collect_quarantine(MOTOR_ROOT, tmp_path)
    assert q["cause"] == "no medido (rc=3)"
    assert q["by_profile"] == {}
    assert q["by_backend"] == {}

    rep = css.build_report(MOTOR_ROOT, _mkdest(tmp_path / "d"), [])
    md = css.render_markdown(rep)
    assert "no medido (rc=3)" in md
    assert "fuente vacia" not in md
    assert "#### Persistencia" not in md


def test_085a_import_ensemble_dispatch_falla(tmp_path):
    """D7 generico: import fallido -> causa declarada y rc GLOBAL = 0."""
    fake_motor = tmp_path / "motor_sin_modulo"
    fake_motor.mkdir()
    dest = _mkdest(tmp_path / "d_modulo")
    _mk_link(dest, motor=fake_motor)

    proc = _run(dest)
    assert proc.returncode == 0, proc.stderr
    assert "cuarentena: modulo no disponible" in proc.stdout
    assert "#### Persistencia" not in proc.stdout


def test_085a_enlace_motor_destino_ausente(tmp_path):
    """D7 especifico: sin enlace resoluble -> mensaje LITERAL y rc GLOBAL = 0."""
    dest = _mkdest(tmp_path / "d_sin_enlace")

    proc = _run(dest)
    assert proc.returncode == 0, proc.stderr
    assert "cuarentena: enlace motor-destino no disponible" in proc.stdout
    assert "modulo no disponible" not in proc.stdout


def test_085a_declara_antiguedad_del_artefacto_en_disco(tmp_path):
    """D4: el artefacto en disco se declara por sha256, nunca se asume vigente."""
    dest = _mkdest(tmp_path / "d_disco")
    _mk_link(dest)
    _mk_events(dest, [_quota_event()])
    (dest / ".agent" / "runtime" / "ensemble" / "backend_quarantine.json").write_text(
        json.dumps(
            {
                "generated_at": "2020-01-01T00:00:00+00:00",
                "fallback_events_sha256": "deadbeef",
            }
        ),
        encoding="utf-8",
    )

    q = json.loads(_run(dest, "--json").stdout)["quarantine"]
    assert q["disk"]["coincide_fuente"] is False

    md = _run(dest).stdout
    assert "coincide_fuente: false" in md
    assert "2020-01-01T00:00:00+00:00" in md


def test_085a_timeout_del_subprocess_no_bloquea_el_arranque(
    tmp_path, monkeypatch, capsys
):
    """D7: timeout/OSError nunca tumba el arranque; rc GLOBAL sigue 0."""
    import scripts.collect_session_state as css

    monkeypatch.setattr(
        css,
        "_run",
        lambda *a, **k: {
            "command": "x",
            "exit_code": None,
            "stdout": "",
            "stderr": "no ejecutable: TimeoutExpired",
        },
    )
    dest = _mkdest(tmp_path / "d_timeout")
    monkeypatch.setattr(
        sys, "argv", ["collect_session_state.py", "--project-root", str(dest)]
    )
    rc = css.main()
    assert rc == 0
    assert "no medido" in capsys.readouterr().out


def test_085a_no_invoca_quarantine_sync(tmp_path, monkeypatch):
    """Forbidden Surface: el recolector JAMAS construye `quarantine --sync`."""
    import scripts.collect_session_state as css

    captured: dict = {}

    def fake(cmd, cwd=None, timeout=120):
        captured["cmd"] = list(cmd)
        return {
            "command": " ".join(cmd),
            "exit_code": 0,
            "stdout": json.dumps(
                {
                    "status": "empty",
                    "cause": None,
                    "by_backend": {},
                    "by_profile": {},
                    "events": 0,
                }
            ),
            "stderr": "",
        }

    monkeypatch.setattr(css, "_run", fake)
    css.collect_quarantine(MOTOR_ROOT, tmp_path)
    cmd = captured["cmd"]
    joined = " ".join(cmd)
    assert "quarantine" not in cmd  # ningun token `quarantine` suelto
    assert "--sync" not in joined
    assert "quarantine --sync" not in joined


def test_085a_timeout_explicito_declarado(tmp_path, monkeypatch):
    """D7/M3: el subprocess lleva un timeout EXPLICITO y bajo, no el default."""
    import scripts.collect_session_state as css

    captured: dict = {}

    def fake(cmd, cwd=None, timeout=120):
        captured["timeout"] = timeout
        return {
            "command": " ".join(cmd),
            "exit_code": 0,
            "stdout": json.dumps(
                {
                    "status": "empty",
                    "cause": None,
                    "by_backend": {},
                    "by_profile": {},
                    "events": 0,
                }
            ),
            "stderr": "",
        }

    monkeypatch.setattr(css, "_run", fake)
    css.collect_quarantine(MOTOR_ROOT, tmp_path)
    assert captured["timeout"] == css.QUARANTINE_TIMEOUT_S
    assert css.QUARANTINE_TIMEOUT_S <= 5


def test_085a_control_negativo_backend_sano_no_se_declara(tmp_path):
    """Con evento presente pero clase no-cuarentenable, no se declara en cuarentena."""
    dest = _mkdest(tmp_path / "d_sano")
    _mk_link(dest)
    _mk_events(
        dest,
        [
            {
                "failure_class": "auth_error",
                "failed_backend": "nan_api",
                "failed_profile": "challenger_nan_qwen",
                "ts": datetime.now(timezone.utc).isoformat(),
            }
        ],
    )

    proc = _run(dest)
    assert proc.returncode == 0, proc.stderr
    assert "challenger_nan_qwen" not in proc.stdout
    assert "fuente vacia" not in proc.stdout


def test_085a_lista_de_veredictos_cerrada_sigue_pasando(tmp_path):
    """La seccion nueva NO declara veredictos: la lista cerrada sigue pasando."""
    # Mismo aislamiento que `test_recolector_no_emite_veredictos`: motor y destino
    # sinteticos con el asunto sembrado. El enlace sigue apuntando al motor real
    # para que la seccion de cuarentena corra el codigo de verdad.
    motor, dest = _mk_seeded_pair(tmp_path, "d_veredictos")
    _mk_link(dest)
    _mk_events(
        dest,
        [_persistence_event(profile=f"profile-{idx}") for idx in range(3)],
    )

    for extra in ([], ["--json"]):
        proc = _run(dest, "--motor-root", str(motor), *extra)
        assert proc.returncode == 0, proc.stderr
        if extra:
            persistence = json.loads(proc.stdout)["quarantine"]["persistence"]
            label_blob = " ".join(entry["label"] for entry in persistence)
        else:
            label_blob = next(
                line
                for line in _persistence_block(proc.stdout).splitlines()
                if "posible baja de servicio" in line
            )
        assert "posible baja de servicio" in label_blob
        assert not _verdicts_in(label_blob)
        assert (
            "#### Persistencia" in proc.stdout
            if not extra
            else "persistence" in proc.stdout
        )
        leaked = _verdicts_in(_scrub_seed(proc.stdout))
        assert not leaked, f"veredicto filtrado: {leaked}"


def test_slugs_de_memoria_se_verifican_antes_de_citarse(tmp_path):
    """Un slug inexistente NO puede salir como citable: seria un paso imposible."""
    dest = _mkdest(tmp_path / "d3")
    proc = _run(dest, "--json", "--slug", "obs-este-slug-no-existe-jamas")
    assert proc.returncode == 0
    rep = json.loads(proc.stdout)
    entry = next(m for m in rep["memory_slugs"] if "no-existe-jamas" in m["slug"])
    assert entry["citable"] is False


def test_dirty_tracked_y_untracked_van_separados(tmp_path):
    """Sumarlos reporta 'sucio' cuando solo hay artefactos nuevos de otra sesion.

    Medido en esta casa: un destino con 7 untracked (artefactos de una sesion de
    diseno) y 0 tracked se leyo como arbol sucio del ejecutor.
    """
    dest = _mkdest(tmp_path / "d4")
    proc = _run(dest, "--json")
    rep = json.loads(proc.stdout)
    destino = next(r for r in rep["repos"] if r["role"] == "repo_destino")
    assert "dirty_tracked" in destino
    assert "dirty_untracked" in destino


def test_skill_es_puntero_no_redeclara_criterios(tmp_path):
    """X-09 (AGENTS.md:472-476): la skill APUNTA, el prompt GOBIERNA."""
    skill = SKILL.read_text(encoding="utf-8")
    assert "source_prompt: prompts/session_hop.md" in skill
    assert "contract_id: cid-session-hop-v1" in skill
    assert "prevalece el prompt" in skill

    prompt = PROMPT.read_text(encoding="utf-8")
    assert "contract_id: cid-session-hop-v1" in prompt
    assert "source_of_truth" in prompt


def test_el_prompt_no_cristaliza_estado(tmp_path):
    """El prompt versionado no puede llevar un SHA de esta maquina.

    Es el defecto que el propio prompt existe para cerrar; cometerlo AL ESCRIBIRLO
    seria la ironia que ya se cazo una vez en su propuesta.
    """
    import re

    prompt = PROMPT.read_text(encoding="utf-8")
    # un sha de 7-40 hex aislado seria estado cristalizado
    assert not re.search(r"\b[0-9a-f]{7,40}\b", prompt), "el prompt cristaliza un SHA"
    assert "C:\\Users" not in prompt and "C:/Users" not in prompt


def test_060j_la_suite_y_el_modo_nombran_el_repo_que_midieron(tmp_path):
    """WOT-2026-060j (a)(b)(c): la atribucion de raiz no puede ser AMBIGUA.

    El recolector mide la suite canonica y el modo SIEMPRE contra `motor_root`,
    aunque se le invoque con `--project-root <destino>`. La tabla de Topologia SI
    distingue ambos repos, asi que un lector razonable ATRIBUYE al destino un dato
    que es del motor.

    Por que importa, medido 2026-09-10: coexisten TRES `last-run.json` en esta
    topologia (motor, destino y worktree) con veredictos DISTINTOS. Sin etiqueta,
    el bloque de arranque reporto la suite como STALE cuando la real estaba VERDE
    y fresca en el worktree, y el lector no tenia forma de saberlo.

    El test corre sobre DOS raices DISTINTAS (`--project-root` != `--motor-root`)
    porque con una sola raiz la atribucion correcta y la ambigua son
    indistinguibles: es justo el caso que el defecto produce.

    Mutacion que debe matarlo (DoD (e1)(e2)): retirar la etiqueta de CUALQUIERA de
    las dos secciones deja este test ROJO.
    """
    dest = _mkdest(tmp_path / "destino")
    motor = tmp_path / "motor_falso"
    (motor / ".agent" / "runtime" / "pytest-safe").mkdir(parents=True)

    proc = _run(dest, "--motor-root", str(motor))
    assert proc.returncode == 0, proc.stderr

    out = proc.stdout
    suite_idx = out.find("### Suite canonica")
    # La linea del modo se localiza por su PREFIJO, no por "Modo:" literal:
    # la etiqueta de raiz se inserta entre el rotulo y los dos puntos, y un
    # find("Modo:") volveria -1 justo cuando el fix ESTA aplicado.
    modo_line = next(
        (ln for ln in out.splitlines() if ln.lstrip().startswith("Modo")), None
    )
    assert suite_idx != -1, "falta la seccion Suite canonica"
    assert modo_line is not None, "falta la linea Modo"

    # (a) La seccion Suite canonica declara de que repo es su dato.
    suite_block = out[suite_idx : suite_idx + 600]
    assert "repo medido:" in suite_block, (
        "`### Suite canonica` no NOMBRA el repo del que procede su dato: con TRES "
        f"last-run.json coexistiendo, el lector no puede atribuirlo. Bloque:{chr(10)}{suite_block[:300]}"
    )

    # (b) La linea Modo: hace lo mismo.
    modo_block = modo_line
    assert "repo medido:" in modo_block, (
        "la linea `Modo:` no NOMBRA el repo sobre el que se detecto "
        f"is_motor_code_only(). Bloque:{chr(10)}{modo_block[:300]}"
    )

    # El rol declarado es el vocabulario canonico, no una ruta improvisada.
    assert "repo medido: repo_motor" in out, (
        "el rol debe ser literalmente `repo_motor` o `repo_destino` (formato fijado "
        "por contrato para que el Builder no lo elija)"
    )
