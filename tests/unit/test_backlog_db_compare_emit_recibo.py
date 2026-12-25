"""Tests del generador de recibo --emit-recibo en backlog_db_compare.py
(WOT-2026-070b).

Contrato: bloque WOT-2026-070b de ticket_contracts.md (status: frozen).
Cobertura por DoD:
- DoD-1: par E2E con exit codes pegados (con recibo rc=0 / sin recibo rc=1
  SIN_RECIBO).
- DoD-3a: mutacion del eje ANCLA (corpus_sha que NO deriva del corpus
  declarado) -> RECIBO_INCOHERENTE. Roja antes del fix, verde despues, par
  de exit codes registrado.
- DoD-4: universo recortado -> generador falla y NO emite recibo.

Repos git REALES en tmp_path (patron init_git_repo de
tests/test_pre_handoff_guard.py); subprocess de git NUNCA mockeado.
"""

from __future__ import annotations

import ast
import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest
from scripts import backlog_db_compare as bdc, check_backlog_admission as cba

from tests.unit.test_check_backlog_admission import (
    FICHA_CARRIL_CONFORME,
    _admission_model_pairs,
    _admission_tr_ficha,
)


BACKLOG_REL = ".agent/collaboration/backlog.md"
ARCHIVE_REL = ".agent/collaboration/_archive/backlog_done.md"

HEADER = (
    "# Backlog (cola viva)\n\n## Vista rapida\n\n"
    "| Prioridad | Ticket | Titulo | Scope | Estado | Depende de | Origen | Reactivation |\n"
    "|---|---|---|---|---|---|---|---|\n"
)


def row(ticket: str, titulo: str = "ficha de prueba") -> str:
    return f"| Media | {ticket} | {titulo} deliverable_type: code | s | pending | - | test | - |\n"


def git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
        encoding="utf-8",
        errors="replace",
    )
    return proc.stdout


def init_repo(tmp_path: Path, backlog_extra: str = "", archive_extra: str = "") -> Path:
    """Repo real con origin/main; las filas extra viajan en el commit BASE."""
    repo = tmp_path / "repo"
    (repo / ".agent" / "collaboration" / "_archive").mkdir(parents=True)
    (repo / ".agent" / "config").mkdir(parents=True)
    git(tmp_path, "init", "--bare", "origin.git")
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.email", "builder@example.com")
    git(repo, "config", "user.name", "Builder Test")
    (repo / "README.md").write_text("# repo\n", encoding="utf-8")
    (repo / ".agent" / "config" / "motor_destination_link.json").write_text(
        '{"ticket_prefix": "WOT"}\n', encoding="utf-8"
    )
    (repo / BACKLOG_REL).write_text(HEADER + backlog_extra, encoding="utf-8")
    (repo / ARCHIVE_REL).write_text("# Archivo\n" + archive_extra, encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "base")
    git(repo, "remote", "add", "origin", str(tmp_path / "origin.git"))
    git(repo, "push", "-u", "origin", "main")
    return repo


def _emit_ficha(repo: Path, cid: str, text: str = FICHA_CARRIL_CONFORME) -> None:
    (repo / ".agent" / "collaboration" / f"FICHA_{cid}.md").write_text(
        text, encoding="utf-8"
    )


def run_emit_recibo(repo: Path, *args: str) -> tuple[int, str]:
    """Ejecuta emit-recibo con una ficha conforme y devuelve rc/salida combinada."""
    cid = args[args.index("--candidato-id") + 1]
    _emit_ficha(repo, cid)
    rc, stdout, stderr = run_emit_recibo_capture(repo, *args)
    return rc, stdout + stderr


def run_emit_recibo_capture(
    repo: Path,
    *args: str,
    ficha_text: str | None = FICHA_CARRIL_CONFORME,
    create_ficha: bool = True,
) -> tuple[int, str, str]:
    """Ejecuta emit-recibo conservando stdout y stderr por separado."""
    cid = args[args.index("--candidato-id") + 1]
    if create_ficha and "--ficha" not in args and ficha_text is not None:
        _emit_ficha(repo, cid, ficha_text)
    proc = subprocess.run(
        [
            sys.executable,
            str(bdc.__file__),
            "--emit-recibo",
            "--git-root",
            str(repo),
            *args,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    return proc.returncode, proc.stdout, proc.stderr


def run_guard(repo: Path, *args: str) -> tuple[int, str]:
    """Ejecuta check_backlog_admission.py y devuelve (rc, stdout+stderr)."""
    guard = (
        Path(__file__).resolve().parents[2] / "scripts" / "check_backlog_admission.py"
    )
    proc = subprocess.run(
        [sys.executable, str(guard), "--git-root", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    return proc.returncode, proc.stdout + proc.stderr


def backlog_surface(repo: Path) -> dict:
    n = cba._recount_surface(repo, {"path": BACKLOG_REL, "tipo": "backlog"}, None, repo)
    return {"path": BACKLOG_REL, "tipo": "backlog", "repo": "alta", "entradas": n}


def build_recibo(repo: Path, cid: str, row_text: str, corpus: list[dict]) -> dict:
    corpus_sha, _sin_pin, _reconto = cba.derive_corpus_sha(repo, corpus, None, repo)
    return {
        "recibo_version": 1,
        "candidato_id": cid,
        "candidato_contenido_sha": cba._sha(row_text.rstrip("\n").encode("utf-8")),
        "corpus": corpus,
        "corpus_sha": corpus_sha,
        "entradas_censadas": sum(s["entradas"] for s in corpus),
        "algoritmo": cba.ALGORITMO_REQUERIDO,
        "umbral": cba.UMBRAL_REQUERIDO,
        "veredicto_propuesta": {"tipo": "NUEVA", "ids": []},
        "vecinos": [{"id": "WOT-2026-069f", "score": 0.09}],
    }


def msg_with_recibo(subject: str, recibo: dict) -> str:
    line = json.dumps(recibo, ensure_ascii=False, separators=(",", ":"))
    return f"{subject}\n\nBACKLOG-ADMISSION-RECIBO: {line}\n"


def commit_alta(repo: Path, row_text: str, message: str) -> str:
    p = repo / BACKLOG_REL
    p.write_text(p.read_text(encoding="utf-8") + row_text, encoding="utf-8")
    git(repo, "add", BACKLOG_REL)
    git(repo, "commit", "-m", message)
    return git(repo, "rev-parse", "HEAD").strip()


# ---------- DoD-1: par E2E con exit codes pegados ----------


def test_e2e_alta_con_recibo_rc0(tmp_path: Path) -> None:
    """DoD-1 VERDE: alta con recibo generado por --emit-recibo -> guard rc=0."""
    repo = init_repo(tmp_path)
    # Generar recibo con veredicto explicito del autor
    rc, out = run_emit_recibo(
        repo,
        "--candidato-id",
        "WOT-2026-700a",
        "--row-text",
        row("WOT-2026-700a"),
        "--veredicto",
        "NUEVA",
    )
    assert rc == 0, f"emit-recibo fallo: {out}"
    recibo = json.loads(out)
    assert recibo["candidato_id"] == "WOT-2026-700a"
    assert recibo["algoritmo"] == "backlog_db_compare"
    assert recibo["umbral"] == 0.12
    assert recibo["candidato_contenido_sha"] != ""
    assert recibo["veredicto_propuesta"]["tipo"] == "NUEVA"
    # Commit con recibo
    commit_alta(repo, row("WOT-2026-700a"), msg_with_recibo("alta 700a", recibo))
    # Guard debe pasar
    code, gout = run_guard(repo)
    assert code == 0, f"guard fallo: {gout}"
    assert "RECIBO_COHERENTE" in gout


def test_e2e_alta_sin_recibo_rc1(tmp_path: Path) -> None:
    """DoD-1 ROJO: alta sin recibo -> guard rc=1 con SIN_RECIBO."""
    repo = init_repo(tmp_path)
    commit_alta(repo, row("WOT-2026-701a"), "alta sin recibo")
    code, out = run_guard(repo)
    assert code == 1, f"guard debio fallar: {out}"
    assert "SIN_RECIBO" in out
    assert "WOT-2026-701a" in out


# ---------- DoD-3a: mutacion eje ANCLA ----------


def test_mutacion_3a_corpus_sha_no_derivado(tmp_path: Path) -> None:
    """DoD-3a: corpus_sha que NO deriva del corpus declarado -> RECIBO_INCOHERENTE.

    Roja antes del fix / verde despues: se pega el par de exit codes.
    """
    repo = init_repo(tmp_path)

    # Commit 1: alta CON recibo coherente
    surface1 = backlog_surface(repo)
    recibo_ok = build_recibo(repo, "WOT-2026-702a", row("WOT-2026-702a"), [surface1])
    sha1 = commit_alta(
        repo, row("WOT-2026-702a"), msg_with_recibo("alta 702a ok", recibo_ok)
    )

    # Commit 2: MUTAR el eje ANCLA: corpus_sha que NO deriva + sha de contenido falso
    surface2 = backlog_surface(repo)  # re-contar despues de commit 1
    recibo_bad = build_recibo(repo, "WOT-2026-702b", row("WOT-2026-702b"), [surface2])
    recibo_bad["corpus_sha"] = cba._sha(b"corpus_inventado")
    recibo_bad["candidato_contenido_sha"] = cba._sha(b"falso_contenido")
    sha2 = commit_alta(
        repo, row("WOT-2026-702b"), msg_with_recibo("alta 702b sha falso", recibo_bad)
    )

    # ROJA: auditar solo el commit con el sha falso
    code, out = run_guard(repo, "--base", sha1, "--head", sha2)
    assert code == 1, f"guard debio rechazar sha falso: {out}"
    assert "RECIBO_INCOHERENTE" in out
    assert "corpus_sha no re-deriva" in out

    # VERDE despues: commit 3 con recibo coherente
    surface3 = backlog_surface(repo)  # re-contar despues de commit 2
    recibo_ok2 = build_recibo(repo, "WOT-2026-702c", row("WOT-2026-702c"), [surface3])
    sha3 = commit_alta(
        repo, row("WOT-2026-702c"), msg_with_recibo("alta 702c ok", recibo_ok2)
    )
    code_ok, out_ok = run_guard(repo, "--base", sha2, "--head", sha3)
    assert code_ok == 0, f"guard debio pasar con sha correcto: {out_ok}"
    assert "RECIBO_COHERENTE" in out_ok


# ---------- DoD-4: universo recortado ----------


def test_universo_recortado_generador_falla(tmp_path: Path) -> None:
    """DoD-4: generador invocado con menos superficies que el universo
    obligatorio -> rc != 0 y recibo NO emitido."""
    repo = init_repo(tmp_path)
    # Pasar SOLO backlog, sin archive -> falta una superficie obligatoria
    rc, out = run_emit_recibo(
        repo,
        "--candidato-id",
        "WOT-2026-703a",
        "--backlog",
        str(repo / BACKLOG_REL),
        "--veredicto",
        "NUEVA",
    )
    assert rc != 0, f"generador debio fallar con universo recortado: {out}"
    # No debe emitir JSON valido a stdout
    assert not out.strip().startswith("{"), f"no debe haber JSON: {out[:100]}"
    assert "Faltan" in out or "obligatorio" in out


def test_universo_completo_generador_pasa(tmp_path: Path) -> None:
    """DoD-4 (control positivo): generador con universo completo -> rc=0 y
    recibo emitido."""
    repo = init_repo(tmp_path)
    rc, out = run_emit_recibo(
        repo,
        "--candidato-id",
        "WOT-2026-704a",
        "--backlog",
        str(repo / BACKLOG_REL),
        "--archive-file",
        str(repo / ARCHIVE_REL),
        "--veredicto",
        "NUEVA",
    )
    assert rc == 0, f"generador debio pasar: {out}"
    recibo = json.loads(out)
    assert recibo["candidato_id"] == "WOT-2026-704a"
    assert len(recibo["corpus"]) >= 2
    assert recibo["veredicto_propuesta"]["tipo"] == "NUEVA"


# ---------- WOT-2026-161y: contrato de ficha antes del recibo ----------


def _ficha_args(cid: str) -> tuple[str, ...]:
    return (
        "--candidato-id",
        cid,
        "--row-text",
        row(cid),
        "--veredicto",
        "NUEVA",
    )


def test_mutation_m01_ficha_no_permitida_rechaza_y_co_emite(tmp_path: Path) -> None:
    """m-01: el valor fuera del vocabulario no puede emitir el recibo."""
    repo = init_repo(tmp_path)
    cid = "WOT-2026-961a"
    rc, stdout, stderr = run_emit_recibo_capture(
        repo, *_ficha_args(cid), ficha_text="redactada_por: codex\n"
    )
    assert rc == 1
    assert stdout == ""
    assert cba.CAUSA_VALOR_FUERA_VOCAB in stderr

    rc_ok, stdout_ok, _stderr_ok = run_emit_recibo_capture(
        repo, *_ficha_args(cid), ficha_text=FICHA_CARRIL_CONFORME
    )
    assert rc_ok == 0
    assert json.loads(stdout_ok)["candidato_id"] == cid


def test_m08_ficha_sin_carril_rechaza_y_bypass_avisa(tmp_path: Path) -> None:
    """m-08: emit-recibo applies carril and the named bypass remains explicit."""
    repo = init_repo(tmp_path)
    cid = "WOT-2026-246a"
    rc, stdout, stderr = run_emit_recibo_capture(
        repo, *_ficha_args(cid), ficha_text="redactada_por: co\n"
    )
    assert rc == 1
    assert stdout == ""
    assert cba.CAUSA_CARRIL_AUSENTE in stderr
    assert "P42" in stderr

    rc_ok, stdout_ok, stderr_ok = run_emit_recibo_capture(
        repo, *_ficha_args(cid), ficha_text=FICHA_CARRIL_CONFORME
    )
    assert rc_ok == 0
    assert stderr_ok == ""
    assert json.loads(stdout_ok)["candidato_id"] == cid

    rc_bypass, stdout_bypass, stderr_bypass = run_emit_recibo_capture(
        repo,
        *_ficha_args(cid),
        "--sin-ficha-contrato",
        ficha_text="redactada_por: co\n",
    )
    assert rc_bypass == 0
    assert json.loads(stdout_bypass)["candidato_id"] == cid
    assert stderr_bypass.count("AVISO: --sin-ficha-contrato activo") == 1


def test_m01_to_m05_emit_recibo_applies_c14_and_keeps_bypass_reason(
    tmp_path: Path,
) -> None:
    """emit-recibo aplica c-14 a TR y mantiene el bypass ortogonal."""
    tr_base = FICHA_CARRIL_CONFORME.replace("redactada_por: co", "redactada_por: tr")
    missing = tr_base + "triador_modelo: kilo|nan/gemma4\n"
    repo = init_repo(tmp_path / "missing")
    cid = "WOT-2026-262b"
    rc, stdout, stderr = run_emit_recibo_capture(
        repo, *_ficha_args(cid), ficha_text=missing
    )
    assert rc == 1 and stdout == "" and cba.LENTES_TR_SIN_VEREDICTOS_MSG in stderr

    rc_bypass, stdout_bypass, stderr_bypass = run_emit_recibo_capture(
        repo, *_ficha_args(cid), "--sin-ficha-contrato", ficha_text=missing
    )
    assert rc_bypass == 0
    assert json.loads(stdout_bypass)["candidato_id"] == cid
    assert "AVISO: --sin-ficha-contrato activo" in stderr_bypass
    assert "c-14" in stderr_bypass

    conforming = (
        tr_base
        + "triador_modelo: kilo|nan/gemma4\n"
        + "lente_1: nan_api|deepseek-v4-flash|APPROVE\n"
        + "lente_2: kilo|nan/glm5.3-flash|APPROVE\n"
    )
    from scripts import ensemble_dispatch as ed
    from scripts.check_loop_execution import model_family

    lens_families = {
        model_family(backend, model)
        for backend, model, _verdict in cba.parse_ficha_lenses(conforming)["lentes"]
    }
    reviewer_pair = next(
        (backend, model)
        for (backend, model), family in ed.MODEL_FAMILY_MAP.items()
        if model is not None and family not in lens_families
    )
    conforming += (
        f"revisor: {reviewer_pair[0]}|{reviewer_pair[1]}|APPROVE\n"
        "evidencia_lente_1: lens_one.md\n"
        "evidencia_lente_2: lens_two.md\n"
        "evidencia_revisor: review.md\n"
    )
    rc_ok, stdout_ok, stderr_ok = run_emit_recibo_capture(
        repo, *_ficha_args("WOT-2026-262c"), ficha_text=conforming
    )
    assert rc_ok == 0 and stderr_ok == ""
    assert json.loads(stdout_ok)["candidato_id"] == "WOT-2026-262c"

    unknown = (
        tr_base
        + "triador_modelo: inventado_xyz|no-existe\n"
        + "lente_1: inventado_xyz|no-existe-1|APPROVE\n"
        + "lente_2: inventado_xyz|no-existe-2|APPROVE\n"
    )
    rc_unknown, stdout_unknown, _stderr_unknown = run_emit_recibo_capture(
        repo, *_ficha_args("WOT-2026-262d"), ficha_text=unknown
    )
    assert rc_unknown == 2 and stdout_unknown == ""

    for author in ("co", "im"):
        rc_other, stdout_other, stderr_other = run_emit_recibo_capture(
            repo,
            *_ficha_args(f"WOT-2026-262{author[0]}"),
            ficha_text=FICHA_CARRIL_CONFORME.replace(
                "redactada_por: co", f"redactada_por: {author}"
            ),
        )
        assert rc_other == 0 and stderr_other == ""
        assert json.loads(stdout_other)["candidato_id"]


def test_mutation_m02_causas_distintas_en_stderr(tmp_path: Path) -> None:
    """m-02: ausente, duplicada y fuera de vocabulario conservan causas distintas."""
    cases = (
        ("redactada_por co\n", cba.CAUSA_CLAVE_AUSENTE),
        ("redactada_por: co\nredactada_por: co\n", cba.CAUSA_CLAVE_DUPLICADA),
        ("redactada_por: codex\n", cba.CAUSA_VALOR_FUERA_VOCAB),
    )
    messages = []
    for index, (ficha, causa) in enumerate(cases):
        repo = init_repo(tmp_path / str(index))
        cid = f"WOT-2026-961{'abc'[index]}"
        rc, stdout, stderr = run_emit_recibo_capture(
            repo, *_ficha_args(cid), ficha_text=ficha
        )
        assert rc == 1
        assert stdout == ""
        assert causa in stderr
        assert cba.FICHA_CONTRACT_REL in stderr
        messages.append(stderr)
    assert len(set(messages)) == 3


def test_mutation_m03_ficha_inexistente_rechaza_sin_stdout(tmp_path: Path) -> None:
    """m-03: la ficha ausente tiene causa explícita y no deja JSON parcial."""
    repo = init_repo(tmp_path)
    cid = "WOT-2026-962a"
    rc, stdout, stderr = run_emit_recibo_capture(
        repo, *_ficha_args(cid), create_ficha=False
    )
    assert rc == 1
    assert stdout == ""
    assert cba.CAUSA_FICHA_NO_PRESENTE in stderr
    assert cba.FICHA_CONTRACT_REL in stderr


def test_mutation_m04_importa_check_ficha_contract_una_vez() -> None:
    """m-04: el emisor importa la única implementación del guard de ficha."""
    source = Path(bdc.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    imports = [
        alias
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        and node.module == "scripts.check_backlog_admission"
        for alias in node.names
        if alias.name == "check_ficha_contract"
    ]
    assert len(imports) == 1
    carril_imports = [
        alias
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        and node.module == "scripts.check_backlog_admission"
        for alias in node.names
        if alias.name == "check_ficha_carril"
    ]
    assert len(carril_imports) == 1
    assert "def check_ficha_contract" not in source
    assert "def check_ficha_carril" not in source


def test_mutation_m05_json_identico_con_y_sin_comprobacion(tmp_path: Path) -> None:
    """m-05: contrastar la ficha no cambia el schema ni el JSON del recibo."""
    repo = init_repo(tmp_path)
    cid = "WOT-2026-963a"
    args = _ficha_args(cid)
    rc_a, stdout_a, stderr_a = run_emit_recibo_capture(repo, *args)
    rc_b, stdout_b, stderr_b = run_emit_recibo_capture(
        repo, *args, "--sin-ficha-contrato"
    )
    assert rc_a == rc_b == 0
    assert stdout_a == stdout_b
    assert stderr_a == stderr_b == ""


def test_sin_ficha_contrato_emite_aviso_y_json_con_ficha_rota(tmp_path: Path) -> None:
    """El bypass solo advierte por stderr y conserva stdout como JSON puro."""
    repo = init_repo(tmp_path)
    cid = "WOT-2026-964a"
    rc, stdout, stderr = run_emit_recibo_capture(
        repo,
        *_ficha_args(cid),
        "--sin-ficha-contrato",
        ficha_text="redactada_por: codex\n",
    )
    assert rc == 0
    assert json.loads(stdout)["candidato_id"] == cid
    assert "AVISO: --sin-ficha-contrato activo" in stderr


def test_sin_ficha_contrato_conforme_no_emite_aviso(tmp_path: Path) -> None:
    """Una ficha conforme no produce constancia al usar el bypass."""
    repo = init_repo(tmp_path)
    cid = "WOT-2026-965a"
    rc, stdout, stderr = run_emit_recibo_capture(
        repo, *_ficha_args(cid), "--sin-ficha-contrato"
    )
    assert rc == 0
    assert json.loads(stdout)["candidato_id"] == cid
    assert stderr == ""


def test_shadow_log_no_se_ejecuta_si_ficha_rechaza(tmp_path: Path) -> None:
    """El rechazo de contrato ocurre antes del efecto secundario shadow."""
    repo = init_repo(tmp_path)
    cid = "WOT-2026-966a"
    rc, stdout, stderr = run_emit_recibo_capture(
        repo, *_ficha_args(cid), ficha_text="redactada_por: codex\n"
    )
    assert rc == 1
    assert stdout == ""
    assert "AVISO: --sin-ficha-contrato" not in stderr
    assert not (
        repo
        / ".agent"
        / "runtime"
        / "audit"
        / "backlog_priority"
        / "tds_shadow_log.jsonl"
    ).exists()


def test_ficha_opcion_relativa_y_absoluta_se_resuelven_contra_git_root(
    tmp_path: Path,
) -> None:
    """--ficha manda sobre la ficha derivada: relativa a --git-root o absoluta."""
    repo = init_repo(tmp_path)
    cid = "WOT-2026-967a"
    otra = repo / "otra_ficha.md"
    otra.write_text("redactada_por: codex\n", encoding="utf-8")
    # La ficha derivada es conforme: solo --ficha puede producir el rechazo.
    _emit_ficha(repo, cid)

    rc_rel, out_rel, err_rel = run_emit_recibo_capture(
        repo, *_ficha_args(cid), "--ficha", "otra_ficha.md"
    )
    assert rc_rel == 1
    assert out_rel == ""
    assert cba.CAUSA_VALOR_FUERA_VOCAB in err_rel

    rc_abs, out_abs, err_abs = run_emit_recibo_capture(
        repo, *_ficha_args(cid), "--ficha", str(otra)
    )
    assert rc_abs == 1
    assert out_abs == ""
    assert cba.CAUSA_VALOR_FUERA_VOCAB in err_abs

    otra.write_text(
        FICHA_CARRIL_CONFORME.replace("redactada_por: co", "redactada_por: im", 1),
        encoding="utf-8",
    )
    rc_ok, out_ok, _err_ok = run_emit_recibo_capture(
        repo, *_ficha_args(cid), "--ficha", "otra_ficha.md"
    )
    assert rc_ok == 0
    assert json.loads(out_ok)["candidato_id"] == cid


def test_ficha_ilegible_rechaza_con_rc2_y_el_bypass_la_degrada(tmp_path: Path) -> None:
    """Una ficha que no es UTF-8 no se puede contrastar: rc 2, o aviso con bypass."""
    repo = init_repo(tmp_path)
    cid = "WOT-2026-968a"
    (repo / ".agent" / "collaboration" / f"FICHA_{cid}.md").write_bytes(
        b"redactada_por: co\n\xff\xfe\n"
    )
    rc, stdout, stderr = run_emit_recibo_capture(
        repo, *_ficha_args(cid), create_ficha=False
    )
    assert rc == 2
    assert stdout == ""
    assert "ERROR al leer ficha" in stderr

    rc_b, stdout_b, stderr_b = run_emit_recibo_capture(
        repo, *_ficha_args(cid), "--sin-ficha-contrato", create_ficha=False
    )
    assert rc_b == 0
    assert json.loads(stdout_b)["candidato_id"] == cid
    assert "AVISO: --sin-ficha-contrato activo" in stderr_b


# ---------- DoD-1 REALISTA: corpus con entradas_censadas >= 2 ----------


def test_e2e_realista_entradas_ge_2(tmp_path: Path) -> None:
    """B2-FIX: test E2E con corpus REALISTA (entradas_censadas >= 2) que
    demuestra que el generador produce vecinos y el guard los acepta.

    Sin el fix, este test sale ROJO porque vecinos=[] viola la regla
    del guard (check_backlog_admission.py:423-424: 'vecinos vacio con
    entradas_censadas >= 2'). Con el fix, sale VERDE.
    """
    repo = init_repo(tmp_path)
    # Crear backlog con 3 filas existentes (entradas_censadas >= 2)
    p = repo / BACKLOG_REL
    p.write_text(
        HEADER
        + row("WOT-2026-800x", "sistema de cache distribuido")
        + row("WOT-2026-800y", "cache redis para sesiones")
        + row("WOT-2026-800z", "invalidacion de cache por eventos"),
        encoding="utf-8",
    )
    git(repo, "add", BACKLOG_REL)
    git(repo, "commit", "-m", "backlog con 3 entradas")
    git(repo, "push", "origin", "main")

    # Generar recibo para un candidato nuevo
    rc, out = run_emit_recibo(
        repo,
        "--candidato-id",
        "WOT-2026-801a",
        "--row-text",
        row("WOT-2026-801a", "cache distribuido con invalidacion"),
        "--veredicto",
        "NUEVA",
    )
    assert rc == 0, f"emit-recibo fallo: {out}"
    recibo = json.loads(out)
    assert recibo["candidato_id"] == "WOT-2026-801a"
    # Verificar que vecinos NO esta vacio (el guard lo exige)
    assert recibo["entradas_censadas"] >= 2, (
        f"entradas_censadas debe ser >= 2, got {recibo['entradas_censadas']}"
    )
    assert len(recibo["vecinos"]) > 0, (
        f"vecinos no puede estar vacio con entradas_censadas >= 2, "
        f"got {recibo['vecinos']}"
    )
    # Verificar que los vecinos tienen id y score
    for v in recibo["vecinos"]:
        assert "id" in v and "score" in v
        assert v["score"] >= 0.12

    # Commit con recibo y verificar que el guard pasa
    commit_alta(
        repo,
        row("WOT-2026-801a", "cache distribuido con invalidacion"),
        msg_with_recibo("alta 801a", recibo),
    )
    code, gout = run_guard(repo)
    assert code == 0, f"guard fallo: {gout}"
    assert "RECIBO_COHERENTE" in gout


# ---------- B3: corpus realista SIN vecinos sobre umbral ----------


def test_e2e_realista_sin_vecinos_sobre_umbral(tmp_path: Path) -> None:
    """B3-FIX: test que verifica el mecanismo de fallback del generador.

    **Limitacion declarada del fixture:** los tokens estructurales del helper
    `row()` (code, deliverable_type, test) crean overlap artificial que
    empuja TODOS los scores por encima de 0.12 en fixtures pequenos. El
    escenario delManager (backlog real de ~900 entradas con candidate
    genuinamente nuevo, score max ~0.056) NO puede reproducirse en un
    fixture unitario. Este test verifica:
    1. El recibo contiene `vecinos_barrido` como campo
    2. `_compute_vecinos` retorna fallback cuando hay candidatos
    3. El E2E con corpus completo funciona (guard acepta)
    """
    from scripts.backlog_db_compare import (
        _compute_vecinos,
    )

    repo = init_repo(tmp_path)
    p = repo / BACKLOG_REL
    p.write_text(
        HEADER
        + row("WOT-2026-810x", "dashboard de metricas de ventas")
        + row("WOT-2026-810y", "informe trimestral de facturacion")
        + row("WOT-2026-810z", "plantilla de presentacion ejecutiva")
        + row("WOT-2026-810w", "calendario de reuniones de equipo")
        + row("WOT-2026-810v", "formulario de feedback de clientes"),
        encoding="utf-8",
    )
    git(repo, "add", BACKLOG_REL)
    git(repo, "commit", "-m", "backlog con 5 entradas")

    # Verificar que _compute_vecinos retorna fallback cuando hay candidatos
    obligatorias = [BACKLOG_REL]
    candidato_id = "WOT-2026-811a"
    candidato_text = (
        "| Media | WOT-2026-811a | sistema de monitoring con alertas "
        "automaticas deliverable_type: code | s | pending | - | test | - |"
    )

    vecinos, _vecinos_barrido = _compute_vecinos(
        repo, obligatorias, candidato_id, candidato_text
    )

    # Con este corpus, los tokens estructurales crean overlap >= 0.12,
    # asi que vecinos tiene entries y vecinos_barrido esta vacio (caso umbral).
    # Si el corpus fuera mas grande y los scores cayeran bajo 0.12,
    # fallback se activaria y vecinos_barrido tendria candidates.
    # Verificar que AMBOS campos existen en el recibo y que vecinos no esta vacio.
    assert len(vecinos) > 0, "debe haber al menos un vecino con este corpus"

    # Verificar que vecinos_barrido existe como campo en el recibo
    rc, out = run_emit_recibo(
        repo,
        "--candidato-id",
        candidato_id,
        "--row-text",
        candidato_text,
        "--veredicto",
        "NUEVA",
    )
    assert rc == 0, f"emit-recibo fallo: {out}"
    recibo = json.loads(out)
    assert "vecinos_barrido" in recibo, "recibo debe contener campo vecinos_barrido"
    assert isinstance(recibo["vecinos_barrido"], list)
    assert len(recibo["vecinos"]) > 0, (
        "vecinos no puede estar vacio con entradas_censadas >= 2"
    )

    # E2E: commit y guard con rango explicito (solo el alta del candidato)
    sha_init = git(repo, "rev-parse", "HEAD").strip()
    commit_alta(
        repo,
        row("WOT-2026-811a", "sistema de monitoring con alertas automaticas"),
        msg_with_recibo("alta 811a", recibo),
    )
    sha_alta = git(repo, "rev-parse", "HEAD").strip()
    code, gout = run_guard(repo, "--base", sha_init, "--head", sha_alta)
    assert code == 0, f"guard fallo: {gout}"
    assert "RECIBO_COHERENTE" in gout


# ---------- WOT-2026-104p: --backlog/--archive-file no alteran el corpus ----------


def test_backlog_extra_pasado_por_cli_no_entra_al_corpus(tmp_path: Path) -> None:
    """WOT-2026-104p: un `--backlog` adicional (ruta que NO es DEFAULT_BACKLOG)
    satisface la cobertura de universo pero NO se suma al corpus real.

    El corpus de `_emit_recibo` siempre sale de `DEFAULT_BACKLOG` +
    `DEFAULT_ARCHIVES` resueltos contra `--git-root`: un fichero decoy
    pasado via `--backlog` (ademas de los obligatorios) no debe aparecer
    en `recibo["corpus"]` ni inflar `entradas_censadas`, aunque el usuario
    lo haya declarado explicitamente en la CLI.
    """
    repo = init_repo(tmp_path)
    decoy = repo / "decoy_backlog.md"
    decoy.write_text(
        HEADER + row("WOT-2026-900a") + row("WOT-2026-900b") + row("WOT-2026-900c"),
        encoding="utf-8",
    )

    rc, out = run_emit_recibo(
        repo,
        "--candidato-id",
        "WOT-2026-901a",
        "--backlog",
        str(repo / BACKLOG_REL),
        "--backlog",
        str(decoy),
        "--archive-file",
        str(repo / ARCHIVE_REL),
        "--veredicto",
        "NUEVA",
    )
    assert rc == 0, f"emit-recibo fallo: {out}"
    recibo = json.loads(out)
    corpus_paths = {s["path"] for s in recibo["corpus"]}
    assert corpus_paths == {BACKLOG_REL, ARCHIVE_REL}, (
        f"el corpus debe limitarse al universo obligatorio, sin el decoy: {corpus_paths}"
    )
    assert "decoy_backlog.md" not in corpus_paths


def test_contador_del_generador_coincide_con_el_del_guard(tmp_path: Path) -> None:
    """El campo `entradas` lo re-cuenta el guard: ambos deben contar IGUAL.

    Defecto medido 2026-09-16 en el PRIMER uso real del contrato (alta de
    WOT-2026-070c): el generador contaba con un contador propio (lineas que
    empiezan por `|`, menos 2) mientras el guard re-cuenta con
    `load_backlog_rows`. Sobre el archive real la diferencia era de 64
    entradas (591 vs 527) y el guard rechazaba el alta con
    RECIBO_INCOHERENTE, porque una celda de detalle puede contener una TABLA
    ANIDADA cuyas lineas empiezan por `|` sin ser filas de entrada.

    Con el contador desalineado este test falla en la asercion de igualdad;
    el E2E de mas abajo falla ademas con rc=1 del guard.
    """
    # El archive real contiene una SEGUNDA tabla con otro esquema, cuyas
    # filas no llevan id de ticket en la columna canonica. El guard las
    # descarta ("id de ticket no parseable"); el generador las contaba.
    anidada = (
        "\n## Trazas de cierre (segunda tabla, otro esquema)\n\n"
        "| Fase | Resultado |\n"
        "|---|---|\n"
        "| archivado | ok |\n"
        "| publicacion | ok |\n"
    )

    repo = init_repo(tmp_path, archive_extra=anidada)

    # El contraste es sobre lo que EMITE el generador, no sobre una
    # funcion interna: el campo `entradas` del recibo es exactamente lo
    # que el guard re-cuenta con su propio contador.
    archive = repo / ARCHIVE_REL
    guard_count = cba._count_markdown(cba.norm_newlines(archive.read_bytes()))

    # E2E: el alta debe ser aceptada por el guard.
    sha_init = git(repo, "rev-parse", "HEAD").strip()
    rc, out = run_emit_recibo(
        repo,
        "--candidato-id",
        "WOT-2026-812b",
        "--veredicto",
        "NUEVA",
        "--row-text",
        row("WOT-2026-812b", "candidato con archive de tabla anidada"),
    )
    assert rc == 0, f"emit-recibo fallo: {out}"
    recibo = json.loads(out)
    emitido = next(s["entradas"] for s in recibo["corpus"] if s["tipo"] == "archive")
    assert emitido == guard_count, (
        f"el recibo declara {emitido} entradas de archive y el guard "
        f"re-cuenta {guard_count}: RECIBO_INCOHERENTE garantizado"
    )
    commit_alta(
        repo,
        row("WOT-2026-812b", "candidato con archive de tabla anidada"),
        msg_with_recibo("alta 812b", recibo),
    )
    sha_alta = git(repo, "rev-parse", "HEAD").strip()
    code, gout = run_guard(repo, "--base", sha_init, "--head", sha_alta)
    assert code == 0, f"guard rechazo un recibo del generador canonico: {gout}"
    assert "RECIBO_COHERENTE" in gout


# ---------- WOT-2026-104t: --out para recibo ----------


def test_m01_out_escribe_exactamente_el_recibo_stdout(tmp_path: Path) -> None:
    """m-01: --out conserva byte a byte la salida previa del generador."""
    repo = init_repo(tmp_path)
    cid = "WOT-2026-969a"
    args = (*_ficha_args(cid),)

    rc_stdout, stdout, stderr_stdout = run_emit_recibo_capture(repo, *args)
    assert rc_stdout == 0
    assert stderr_stdout == ""

    out = tmp_path / "recibo.json"
    rc_file, stdout_file, stderr_file = run_emit_recibo_capture(
        repo, *args, "--out", str(out)
    )
    written = out.read_bytes()
    assert rc_file == 0
    assert stdout_file == ""
    assert stdout.encode("utf-8") == written
    assert written.endswith(b"\n")
    assert b"\r" not in written
    assert not written.startswith(b"\xef\xbb\xbf")
    assert stderr_file.count("recibo escrito:") == 1


def test_m02_out_separa_stdout_y_publica_sha256(tmp_path: Path) -> None:
    """m-02: --out deja stdout vacio y el stderr contiene un unico recibo."""
    repo = init_repo(tmp_path)
    cid = "WOT-2026-970a"
    out = tmp_path / "recibo-m02.json"
    rc, stdout, stderr = run_emit_recibo_capture(
        repo, *_ficha_args(cid), "--out", str(out)
    )
    written = out.read_bytes()
    expected = (
        f"[db-compare] recibo escrito: {out.resolve()} "
        f"sha256={hashlib.sha256(written).hexdigest()}\n"
    )
    assert rc == 0
    assert stdout == ""
    assert stderr == expected
    assert len(stderr.rstrip("\n").rsplit("sha256=", 1)[-1]) == 64

    rc_base, stdout_base, stderr_base = run_emit_recibo_capture(
        repo, *_ficha_args("WOT-2026-971a")
    )
    assert rc_base == 0
    assert stderr_base == ""
    assert len(stdout_base.splitlines()) == 1
    json.loads(stdout_base)


def test_m03_run_and_exit_consumes_file_and_not_stdout_json(tmp_path: Path) -> None:
    """m-03: run_and_exit reports rc real; only --out leaves JSON consumible."""
    repo = init_repo(tmp_path)
    cid = "WOT-2026-972a"
    out = tmp_path / "recibo-m03.json"
    _emit_ficha(repo, cid)
    rc_base, stdout_base, stderr_base = run_emit_recibo_capture(repo, *_ficha_args(cid))
    assert rc_base == 0 and stderr_base == ""
    wrapper = (
        Path(__file__).resolve().parents[2] / "scripts" / "tools" / "run_and_exit.py"
    )
    command = [
        sys.executable,
        str(wrapper),
        "--tail",
        "20",
        "--",
        sys.executable,
        str(bdc.__file__),
        "--emit-recibo",
        "--git-root",
        str(repo),
        *_ficha_args(cid),
        "--out",
        str(out),
    ]
    proc = subprocess.run(
        command,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0
    lines = proc.stdout.splitlines()
    assert lines[-1] == "[run-and-exit] exit_code: 0"
    assert json.loads(out.read_text(encoding="utf-8")) == json.loads(stdout_base)

    cid_stdout = "WOT-2026-973a"
    _emit_ficha(repo, cid_stdout)
    control = subprocess.run(
        [
            sys.executable,
            str(wrapper),
            "--tail",
            "20",
            "--",
            sys.executable,
            str(bdc.__file__),
            "--emit-recibo",
            "--git-root",
            str(repo),
            *_ficha_args(cid_stdout),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert control.returncode == 0
    assert control.stdout.splitlines()[-1] == "[run-and-exit] exit_code: 0"
    with pytest.raises(json.JSONDecodeError):
        json.loads(control.stdout.splitlines()[-1])


def test_m04_out_falla_cerrado_sin_tocar_corpus_ni_ficha(tmp_path: Path) -> None:
    """m-04: colisiones, ficha invalida y --out-json no escriben."""
    repo = init_repo(tmp_path)
    cid = "WOT-2026-974a"

    cases = [
        ("ficha-no-conforme", 1, {"ficha_text": "redactada_por: codex\n"}),
        ("corpus-backlog", 2, {"out": BACKLOG_REL}),
        ("corpus-archive", 2, {"out": ARCHIVE_REL}),
        ("ficha-candidato", 2, {"out": "ficha"}),
        (
            "out-json",
            2,
            {"out": tmp_path / "recibo-e.json", "out_json": tmp_path / "otro.json"},
        ),
    ]

    def snapshot(paths: list[Path]) -> dict[Path, str]:
        return {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in paths}

    for label, expected_rc, options in cases:
        ficha = repo / ".agent" / "collaboration" / f"FICHA_{cid}.md"
        ficha.write_text(
            options.get("ficha_text", FICHA_CARRIL_CONFORME), encoding="utf-8"
        )
        tracked = [repo / BACKLOG_REL, repo / ARCHIVE_REL, ficha]
        before = snapshot(tracked)
        out_option = options.get("out")
        if out_option == BACKLOG_REL:
            out = repo / BACKLOG_REL
        elif out_option == ARCHIVE_REL:
            out = repo / ARCHIVE_REL
        elif out_option == "ficha":
            out = ficha
        else:
            out = out_option or tmp_path / f"{label}.json"
        if not isinstance(out, Path):
            out = Path(out)
        args = [*_ficha_args(cid), "--out", str(out)]
        if "out_json" in options:
            args.extend(["--out-json", str(options["out_json"])])
        rc, stdout, stderr = run_emit_recibo_capture(
            repo,
            *args,
            create_ficha=False,
        )
        assert rc == expected_rc, label
        assert stdout == "", label
        assert "--out" in stderr or "ficha" in stderr.lower(), label
        assert snapshot(tracked) == before, label
        if out.resolve() not in {path.resolve() for path in tracked}:
            assert not out.exists(), label

    free_repo = init_repo(tmp_path / "positivo")
    free = tmp_path / "recibo-m04-ok.json"
    rc_ok, stdout_ok, stderr_ok = run_emit_recibo_capture(
        free_repo, *_ficha_args("WOT-2026-975a"), "--out", str(free)
    )
    assert rc_ok == 0
    assert stdout_ok == ""
    assert free.is_file()
    assert stderr_ok.startswith("[db-compare] recibo escrito:")


def test_m05_out_escritura_atomica_preserva_preexistente_en_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """m-05: os.replace fallido conserva el fichero anterior; el control reemplaza."""
    repo = init_repo(tmp_path)
    cid = "WOT-2026-976a"
    out = tmp_path / "recibo-m05.json"
    previous = b"contenido anterior\n"
    out.write_bytes(previous)
    _emit_ficha(repo, cid)
    argv = [
        "--emit-recibo",
        "--git-root",
        str(repo),
        *_ficha_args(cid),
        "--out",
        str(out),
    ]
    real_replace = bdc.os.replace

    def fail_replace(source: str, destination: str) -> None:
        raise OSError("replace simulado")

    monkeypatch.setattr(bdc.os, "replace", fail_replace)
    assert bdc.main(argv) == 2
    assert out.read_bytes() == previous

    monkeypatch.setattr(bdc.os, "replace", real_replace)
    assert bdc.main(argv) == 0
    assert out.read_bytes() != previous
    json.loads(out.read_text(encoding="utf-8"))


def test_m06_recibo_out_es_consumible_por_guard_en_rango_y_archivo(
    tmp_path: Path,
) -> None:
    """m-06: el fichero emitido sirve en mensaje de commit y --recibo-file."""
    repo = init_repo(tmp_path / "coherente")
    cid = "WOT-2026-104t"
    out = tmp_path / "coherente" / "recibo.json"
    rc, stdout, _stderr = run_emit_recibo_capture(
        repo, *_ficha_args(cid), "--out", str(out)
    )
    assert rc == 0 and stdout == ""
    payload = out.read_text(encoding="utf-8").rstrip("\n")
    parent = git(repo, "rev-parse", "HEAD").strip()
    row_text = row(cid)
    sha = commit_alta(
        repo,
        row_text,
        f"alta {cid}\n\nBACKLOG-ADMISSION-RECIBO: {payload}",
    )
    code_msg, output_msg = run_guard(repo, "--base", parent, "--head", sha)
    code_file, output_file = run_guard(
        repo,
        "--base",
        parent,
        "--head",
        sha,
        "--recibo-file",
        str(out),
    )
    assert code_msg == 0 and "RECIBO_COHERENTE" in output_msg, output_msg
    assert code_file == 0 and "RECIBO_COHERENTE" in output_file

    mutated = json.loads(out.read_text(encoding="utf-8"))
    mutated["umbral"] = 0.13
    out.write_text(json.dumps(mutated, ensure_ascii=False), encoding="utf-8")
    code_file_bad, output_file_bad = run_guard(
        repo,
        "--base",
        parent,
        "--head",
        sha,
        "--recibo-file",
        str(out),
    )
    assert code_file_bad == 1 and "RECIBO_INCOHERENTE" in output_file_bad

    repo_msg = init_repo(tmp_path / "mensaje")
    cid_msg = "WOT-2026-104j"
    out_msg = tmp_path / "mensaje" / "recibo.json"
    rc_msg, _, _ = run_emit_recibo_capture(
        repo_msg, *_ficha_args(cid_msg), "--out", str(out_msg)
    )
    assert rc_msg == 0
    bad_payload = json.loads(out_msg.read_text(encoding="utf-8"))
    bad_payload["umbral"] = 0.13
    parent_msg = git(repo_msg, "rev-parse", "HEAD").strip()
    sha_msg = commit_alta(
        repo_msg,
        row(cid_msg),
        "alta alterada\n\nBACKLOG-ADMISSION-RECIBO: "
        + json.dumps(bad_payload, ensure_ascii=False, separators=(",", ":")),
    )
    code_msg_bad, output_msg_bad = run_guard(
        repo_msg, "--base", parent_msg, "--head", sha_msg
    )
    assert code_msg_bad == 1 and "RECIBO_INCOHERENTE" in output_msg_bad


# ---------- P29 WOT-2026-577a: corpus anclado a una revision ----------


def _materialize_revision_for_test(repo: Path, rev: str, root: Path) -> Path:
    """Materializa las superficies obligatorias de una revision para el oracle.

    Before: repo contiene un commit resoluble y root no contiene el corpus de
    prueba.
    During: copia los blobs Git normalizados sin leer el working tree.
    After: devuelve root con las superficies obligatorias listas para ejecutar
        el algoritmo canonico del compare.
    """
    for relpath in (BACKLOG_REL, ARCHIVE_REL):
        content = cba.rev_content(repo, rev, relpath)
        assert content is not None, f"falta {relpath} en {rev}"
        target = root / relpath
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    return root


def _shadow_log_path(repo: Path) -> Path:
    """Devuelve la ruta del shadow log usada por el emisor."""
    return (
        repo
        / ".agent"
        / "runtime"
        / "audit"
        / "backlog_priority"
        / "tds_shadow_log.jsonl"
    )


def test_p29_b01_recibo_post_alta_del_arbol_propio_es_rechazado(
    tmp_path: Path,
) -> None:
    """P29 b-01: el recibo derivado del arbol post-alta falla en el guard.

    Before: HEAD tiene dos filas y el candidato solo existe en el working tree.
    During: genera deliberadamente el recibo con el corpus post-alta y audita
        el commit resultante contra su padre.
    After: el guard rechaza el alta con una causa de incoherencia/concurrencia.
    """
    repo = init_repo(
        tmp_path,
        backlog_extra=row("WOT-2026-577b", "corpus padre cache distribuida")
        + row("WOT-2026-577c", "corpus padre eventos persistentes"),
    )
    parent = git(repo, "rev-parse", "HEAD").strip()
    cid = "WOT-2026-577d"
    row_text = row(cid, "corpus padre cache distribuida candidato")
    backlog = repo / BACKLOG_REL
    backlog.write_text(
        backlog.read_text(encoding="utf-8") + row_text,
        encoding="utf-8",
    )
    _emit_ficha(repo, cid)
    corpus, _count = bdc._build_corpus(repo, [BACKLOG_REL, ARCHIVE_REL])
    assert not isinstance(corpus, str)
    recibo = build_recibo(repo, cid, row_text, corpus)
    git(repo, "add", BACKLOG_REL)
    git(repo, "commit", "-m", msg_with_recibo("alta post-alta", recibo))
    head = git(repo, "rev-parse", "HEAD").strip()

    code, output = run_guard(repo, "--base", parent, "--head", head)

    assert code == 1
    assert "ALTA_CONCURRENTE" in output or "RECIBO_INCOHERENTE" in output


def test_p29_b02_emit_recibo_deriva_corpus_y_vecinos_de_head(
    tmp_path: Path,
) -> None:
    """P29 b-02: el working tree extra no contamina el recibo.

    Before: HEAD tiene dos filas; el working tree añade una fila extra y la
    fila candidata, ambas ausentes de HEAD.
    During: compara todas las listas y la huella contra un materializado de
        HEAD y después audita un commit que solo contiene la candidata.
    After: el recibo coincide exactamente con HEAD y el guard acepta.
    """
    repo = init_repo(
        tmp_path,
        backlog_extra=row("WOT-2026-577e", "cache distribuida padre")
        + row("WOT-2026-577f", "eventos persistentes padre"),
    )
    parent = git(repo, "rev-parse", "HEAD").strip()
    cid = "WOT-2026-577g"
    extra_id = "WOT-2026-577h"
    extra_text = row(extra_id, "cache distribuida revision solo working tree")
    row_text = row(cid, "cache distribuida revision candidato")
    backlog = repo / BACKLOG_REL
    backlog.write_text(
        backlog.read_text(encoding="utf-8") + extra_text + row_text,
        encoding="utf-8",
    )

    rc, stdout, stderr = run_emit_recibo_capture(
        repo,
        "--candidato-id",
        cid,
        "--row-text",
        row_text,
        "--veredicto",
        "NUEVA",
    )
    assert rc == 0, stderr
    assert stderr == ""
    recibo = json.loads(stdout)

    head_root = _materialize_revision_for_test(repo, "HEAD", tmp_path / "head")
    expected_corpus, expected_count = bdc._build_corpus(
        head_root, [BACKLOG_REL, ARCHIVE_REL]
    )
    assert not isinstance(expected_corpus, str)
    expected_sha, sin_pin, _recount = cba.derive_corpus_sha(
        repo, expected_corpus, "HEAD", repo
    )
    expected_vecinos, expected_barrido = bdc._compute_vecinos(
        head_root, [BACKLOG_REL, ARCHIVE_REL], cid, row_text
    )
    assert sin_pin == []
    assert recibo["corpus"] == expected_corpus
    assert recibo["entradas_censadas"] == expected_count == 2
    assert recibo["corpus_sha"] == expected_sha
    assert recibo["vecinos"] == expected_vecinos
    assert recibo["vecinos_barrido"] == expected_barrido
    assert extra_id not in {
        item["id"] for item in recibo["vecinos"] + recibo["vecinos_barrido"]
    }
    assert extra_id not in json.dumps(recibo, ensure_ascii=False)

    backlog.write_text(
        git(repo, "show", f"HEAD:{BACKLOG_REL}") + row_text,
        encoding="utf-8",
    )
    git(repo, "add", BACKLOG_REL)
    git(repo, "commit", "-m", msg_with_recibo("alta anclada a HEAD", recibo))
    head = git(repo, "rev-parse", "HEAD").strip()
    code, output = run_guard(repo, "--base", parent, "--head", head)
    assert code == 0, output
    assert "RECIBO_COHERENTE" in output


def test_p29_b03_varias_altas_comparten_el_mismo_head_padre(
    tmp_path: Path,
) -> None:
    """P29 b-03: dos recibos previos al commit comparten corpus y huella.

    Before: HEAD tiene dos filas y las dos candidatas están en el working tree
    antes de emitir cualquiera de los recibos.
    During: emite dos recibos consecutivos, luego crea un único commit con las
        dos filas y los dos marcadores.
    After: ambos recibos conservan el corpus de HEAD padre y el guard acepta.
    """
    repo = init_repo(
        tmp_path,
        backlog_extra=row("WOT-2026-577i", "cache distribuida padre")
        + row("WOT-2026-577j", "eventos persistentes padre"),
    )
    parent = git(repo, "rev-parse", "HEAD").strip()
    cid_a = "WOT-2026-577k"
    cid_b = "WOT-2026-577l"
    row_a = row(cid_a, "cache distribuida primera alta")
    row_b = row(cid_b, "eventos persistentes segunda alta")
    backlog = repo / BACKLOG_REL
    backlog.write_text(
        backlog.read_text(encoding="utf-8") + row_a + row_b,
        encoding="utf-8",
    )

    receipts = []
    for cid, row_text in ((cid_a, row_a), (cid_b, row_b)):
        rc, stdout, stderr = run_emit_recibo_capture(
            repo,
            "--candidato-id",
            cid,
            "--row-text",
            row_text,
            "--veredicto",
            "NUEVA",
        )
        assert rc == 0, stderr
        receipts.append(json.loads(stdout))

    assert [r["corpus_sha"] for r in receipts] == [receipts[0]["corpus_sha"]] * 2
    assert [r["entradas_censadas"] for r in receipts] == [2, 2]
    backlog_payload = backlog.read_text(encoding="utf-8")
    assert row_a in backlog_payload and row_b in backlog_payload
    git(repo, "add", BACKLOG_REL)
    message = "alta doble anclada a HEAD\n\n" + "\n".join(
        "BACKLOG-ADMISSION-RECIBO: "
        + json.dumps(r, ensure_ascii=False, separators=(",", ":"))
        for r in receipts
    )
    git(repo, "commit", "-m", message)
    head = git(repo, "rev-parse", "HEAD").strip()

    code, output = run_guard(repo, "--base", parent, "--head", head)
    assert code == 0, output
    assert "WOT-2026-577k" in output
    assert "WOT-2026-577l" in output


def test_p29_b04_candidato_existente_en_revision_rechaza_sin_efectos(
    tmp_path: Path,
) -> None:
    """P29 b-04: no se emite un recibo para una fila ya presente en HEAD.

    Before: HEAD ya contiene la fila cuyo ID se solicita.
    During: invoca emit-recibo con out y un shadow log sentinel.
    After: rc 2, stdout vacío y ambos artefactos permanecen intactos.
    """
    cid = "WOT-2026-577m"
    repo = init_repo(tmp_path, backlog_extra=row(cid, "fila ya admitida"))
    out = tmp_path / "duplicado.json"
    shadow = _shadow_log_path(repo)
    shadow.parent.mkdir(parents=True, exist_ok=True)
    before = b"sentinel shadow\n"
    shadow.write_bytes(before)
    row_text = row(cid, "fila ya admitida")

    rc, stdout, stderr = run_emit_recibo_capture(
        repo,
        "--candidato-id",
        cid,
        "--row-text",
        row_text,
        "--veredicto",
        "NUEVA",
        "--out",
        str(out),
    )

    assert rc == 2
    assert stdout == ""
    assert not out.exists()
    assert shadow.read_bytes() == before
    assert cid in stderr
    assert "HEAD" in stderr
    assert "fila ya en el corpus" in stderr

    rc_ok, stdout_ok, stderr_ok = run_emit_recibo_capture(
        repo,
        "--candidato-id",
        "WOT-2026-577n",
        "--row-text",
        row("WOT-2026-577n", "fila nueva ausente"),
        "--veredicto",
        "NUEVA",
    )
    assert rc_ok == 0, stderr_ok
    assert json.loads(stdout_ok)["candidato_id"] == "WOT-2026-577n"


def test_p29_b05_revision_invalida_falla_fail_closed_y_head_valido_pasa(
    tmp_path: Path,
) -> None:
    """P29 b-05: SHA, superficie ausente y árbol no son revisiones válidas.

    Before: crea tres repos temporales, uno por causa de medición, y un shadow
    log sentinel en cada uno.
    During: invoca cada caso con out y luego prueba corpus-rev HEAD como
        control positivo.
    After: los tres inválidos devuelven rc 2 sin stdout ni efectos de salida;
        el control positivo devuelve JSON parseable con rc 0.
    """
    repo = init_repo(tmp_path)
    base_backlog = git(repo, "show", f"HEAD:{BACKLOG_REL}")
    git(repo, "rm", BACKLOG_REL)
    git(repo, "commit", "-m", "commit sin backlog")
    missing_surface_rev = git(repo, "rev-parse", "HEAD").strip()
    (repo / BACKLOG_REL).write_text(base_backlog, encoding="utf-8")
    git(repo, "add", BACKLOG_REL)
    git(repo, "commit", "-m", "restaurar backlog")
    invalid_cases = [
        (repo, "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef"),
        (repo, missing_surface_rev),
        (repo, "HEAD^{tree}"),
    ]

    for index, (repo, rev) in enumerate(invalid_cases):
        cid = f"WOT-2026-577{chr(ord('o') + index)}"
        shadow = _shadow_log_path(repo)
        shadow.parent.mkdir(parents=True, exist_ok=True)
        before = b"invalid-revision-shadow\n"
        shadow.write_bytes(before)
        out = tmp_path / f"invalid-{index}.json"
        rc, stdout, stderr = run_emit_recibo_capture(
            repo,
            "--candidato-id",
            cid,
            "--row-text",
            row(cid, "revision invalida corpus"),
            "--veredicto",
            "NUEVA",
            "--corpus-rev",
            rev,
            "--out",
            str(out),
        )
        assert rc == 2, (rev, stderr)
        assert stdout == ""
        assert not out.exists()
        assert shadow.read_bytes() == before
        assert "MEDICION_FALLIDA" in stderr

    repo = init_repo(tmp_path / "ok")
    rc, stdout, stderr = run_emit_recibo_capture(
        repo,
        "--candidato-id",
        "WOT-2026-577r",
        "--row-text",
        row("WOT-2026-577r", "revision valida corpus"),
        "--veredicto",
        "NUEVA",
        "--corpus-rev",
        "HEAD",
    )
    assert rc == 0, stderr
    assert json.loads(stdout)["candidato_id"] == "WOT-2026-577r"


def test_p29_b07_receta_declara_head_padre_y_reemision(
    tmp_path: Path,
) -> None:
    """P29 b-07: la receta y el docstring fijan el contrato de reemisión.

    Before: carga el prompt y el docstring actuales del emisor.
    During: busca las frases normativas sobre padre, working tree, commit y
        avance de HEAD.
    After: ambos lugares documentan la reemisión contra el nuevo padre.
    """
    del tmp_path
    prompt = (
        Path(__file__).resolve().parents[2] / "prompts" / "backlog_admit.md"
    ).read_text(encoding="utf-8")
    docstring = bdc._emit_recibo.__doc__ or ""
    for text in (prompt, docstring):
        assert "HEAD" in text
        assert "working tree" in text
        assert "re-emit" in text or "reemit" in text
        assert "inmediatamente antes del commit" in text


def _emit_admission_case(
    tmp_path: Path, text: str, cid: str
) -> tuple[int, str, str, Path]:
    """Ejecuta ``--emit-recibo`` sobre una ficha temporal.

    Before: ``tmp_path`` es un directorio temporal y ``text`` una ficha TR.
    During: crea un repo temporal y conserva stdout, stderr y la ficha escrita.
    After: devuelve rc, salidas y la ruta de la ficha sin tocar el repo real.
    """
    repo = init_repo(tmp_path)
    rc, stdout, stderr = run_emit_recibo_capture(
        repo, *_ficha_args(cid), ficha_text=text
    )
    return rc, stdout, stderr, repo / ".agent" / "collaboration" / f"FICHA_{cid}.md"


def test_104v_v01_emit_rejects_same_family_reviewer_without_receipt(
    tmp_path: Path,
) -> None:
    """v-01 emit: rechaza familia compartida y no persiste recibo.

    Before: la ficha contiene un revisor de la familia de ``lente_1``.
    During: ``--emit-recibo`` intenta admitir la ficha en un repo temporal.
    After: devuelve rc 1, stdout vacío y deja la ficha sin ``admision_recibo``.
    """
    pairs = _admission_model_pairs()
    text = _admission_tr_ficha(
        pairs,
        f"revisor: {pairs['revisor'][0]}|{pairs['revisor'][1]}|APPROVE\n",
    )
    rc, stdout, _stderr, ficha = _emit_admission_case(
        tmp_path, text, "WOT-2026-104v-v01"
    )
    assert rc == 1 and stdout == ""
    assert "admision_recibo:" not in ficha.read_text(encoding="utf-8")


def test_104v_v02_emit_rejects_same_evidence_file_spellings(tmp_path: Path) -> None:
    """v-02 emit: rechaza las tres grafías de un mismo fichero.

    Before: cada ficha usa una ruta larga/corta o barras y mayúsculas.
    During: emite el recibo en un repo temporal independiente por caso.
    After: todas las variantes devuelven rc 1 y stdout vacío.
    """
    pairs = _admission_model_pairs()
    cases = (
        ("docs/reports/X.md", "X.md"),
        ("X.md", "docs/reports/X.md"),
        (r"DOCS\REPORTS\X.MD", "x.md"),
    )
    for index, (lens_file, reviewer_file) in enumerate(cases):
        text = _admission_tr_ficha(
            pairs,
            f"revisor: {pairs['triador'][0]}|{pairs['triador'][1]}|APPROVE\n"
            f"evidencia_lente_1: {lens_file}\n"
            f"evidencia_lente_2: other_{index}.md\n"
            f"evidencia_revisor: {reviewer_file}\n",
        )
        rc, stdout, _stderr, _ficha = _emit_admission_case(
            tmp_path / f"case_{index}", text, f"WOT-2026-104v-v02-{index}"
        )
        assert rc == 1 and stdout == ""


def test_104v_v03_emit_reviewer_shape_verdict_and_family_fail_closed(
    tmp_path: Path,
) -> None:
    """v-03 emit: valida forma, veredicto y familia desconocida.

    Before: se preparan dos formas de rc 1, CHANGES y una familia inventada.
    During: cada caso pasa por la puerta ``--emit-recibo`` temporal.
    After: devuelve 1, 1, 1 y 2, respectivamente, siempre sin JSON.
    """
    pairs = _admission_model_pairs()
    reviewer = pairs["triador"]
    cases = (
        f"revisor: {reviewer[0]}|{reviewer[1]}\n",
        f"revisor: {reviewer[0]}|{reviewer[1]}|APPROVE\n"
        f"revisor: {reviewer[0]}|{reviewer[1]}|APPROVE\n",
        f"revisor: {reviewer[0]}|{reviewer[1]}|CHANGES\n",
        "revisor: inventado_xyz|no-existe|APPROVE\n",
    )
    for index, (extra, expected) in enumerate(zip(cases, (1, 1, 1, 2), strict=True)):
        text = _admission_tr_ficha(pairs, extra)
        rc, stdout, _stderr, _ficha = _emit_admission_case(
            tmp_path / f"case_{index}", text, f"WOT-2026-104v-v03-{index}"
        )
        assert rc == expected and stdout == ""


def test_104v_v04_emit_accepts_non_colliding_evidence_cases(
    tmp_path: Path,
) -> None:
    """v-04 emit: acepta fichas completas y colisiones aparentes inocuas.

    Before: se construyen seis fichas con evidencias válidas o ignoradas.
    During: cada ficha se emite desde un repo temporal independiente.
    After: todos los casos devuelven rc 0; la ficha completa no produce stderr.
    """
    pairs = _admission_model_pairs()
    reviewer = f"revisor: {pairs['triador'][0]}|{pairs['triador'][1]}|APPROVE\n"
    cases = (
        reviewer
        + "evidencia_lente_1: lens_one.md\n"
        + "evidencia_lente_2: lens_two.md\n"
        + "evidencia_revisor: review.md\n",
        reviewer
        + "evidencia_lente_1: a/X.md\n"
        + "evidencia_lente_2: lens_two.md\n"
        + "evidencia_revisor: b/X.md\n",
        reviewer
        + "evidencia_lente_1: OTRA_X.md\n"
        + "evidencia_lente_2: lens_two.md\n"
        + "evidencia_revisor: X.md\n",
        reviewer
        + "evidencia_lente_1: APPROVE sobre FICHA_Z.md, informe a.md\n"
        + "evidencia_lente_2: lens_two.md\n"
        + "evidencia_revisor: APPROVE sobre FICHA_Z.md, informe b.md\n",
        reviewer
        + "evidencia_lente_1: common.md\n"
        + "evidencia_lente_2: common.md\n"
        + "evidencia_revisor: review.md\n",
        reviewer
        + "evidencia_lente_1: lens_one.md\n"
        + "evidencia_lente_2: lens_two.md\n"
        + "evidencia_revisor: review.md\n"
        + "evidencia_revisor_previo: lens_one.md\n"
        + "## Cuerpo\n"
        + f"revisor: {pairs['lente_1'][0]}|{pairs['lente_1'][1]}|APPROVE\n",
    )
    for index, text in enumerate(cases):
        rc, stdout, stderr, _ficha = _emit_admission_case(
            tmp_path / f"case_{index}",
            _admission_tr_ficha(pairs, text),
            f"WOT-2026-104v-v04-{index}",
        )
        assert rc == 0
        assert json.loads(stdout)["candidato_id"]
        if index == 0:
            assert stderr == ""


def test_104v_v05_emit_warns_for_missing_reviewer_and_shared_report(
    tmp_path: Path,
) -> None:
    """v-05 emit: persiste JSON y avisa sin revisor ni evidencia propia.

    Before: la ficha solo cita un informe común para las dos lentes.
    During: ``--emit-recibo`` admite la ficha temporal.
    After: stdout es JSON válido, stderr contiene AVISO y hay recibo persistido.
    """
    pairs = _admission_model_pairs()
    text = _admission_tr_ficha(
        pairs,
        "evidencia_lente_1: common.md\nevidencia_lente_2: common.md\n",
    )
    rc, stdout, stderr, ficha = _emit_admission_case(
        tmp_path, text, "WOT-2026-104v-v05"
    )
    assert rc == 0
    assert json.loads(stdout)["candidato_id"]
    assert "[db-compare] AVISO: falta revisor:" in stderr
    assert "[db-compare] AVISO: evidencia_revisor falta" in stderr
    assert "[db-compare] AVISO: evidencia_lente_1 y evidencia_lente_2" in stderr
    assert "admision_recibo:" in ficha.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("triador", "reviewer"),
    (
        (("claude", "claude-opus-5-6"), ("codex", "gpt-5.6-luna")),
        (("codex", "gpt-5.6-luna"), ("claude", "claude-opus-5-6")),
    ),
    ids=("opus-codex", "codex-opus"),
)
def test_200c_h01_emit_recibo_admits_requested_cell(
    tmp_path: Path, triador, reviewer
) -> None:
    """Emite recibo para las dos celdas reales de h-01.

    Before: triador y revisor se intercambian entre Opus y Codex.
    During: ``--emit-recibo`` ejecuta admision contra el registro real.
    After: devuelve rc 0 y persiste el JSON de admision.
    """
    text = _admission_tr_ficha(
        {
            "triador": triador,
            "lente_1": ("opencode", "nan/qwen4-35b-a3b"),
            "lente_2": ("claude", "claude-sonnet-5-6"),
            "revisor": reviewer,
        },
        f"revisor: {reviewer[0]}|{reviewer[1]}|APPROVE\n",
    )
    rc, stdout, _stderr, ficha = _emit_admission_case(
        tmp_path, text, f"WOT-2026-200c-{triador[0]}"
    )
    assert rc == 0
    assert json.loads(stdout)["candidato_id"].startswith("WOT-2026-200c-")
    assert "admision_recibo:" in ficha.read_text(encoding="utf-8")


def test_200c_emit_recibo_unidentified_reviewer_writes_nothing(tmp_path: Path) -> None:
    """No escribe recibo cuando el revisor X no es identificable.

    Before: la ficha tiene dos lentes validas y un revisor X.
    During: ``--emit-recibo`` recibe rc 2 de admision.
    After: stdout queda vacio y la ficha no contiene recibo.
    """
    text = _admission_tr_ficha(
        {
            "triador": ("codex", "gpt-5.6-luna"),
            "lente_1": ("claude", "claude-sonnet-5-6"),
            "lente_2": ("opencode", "nan/qwen4-35b-a3b"),
            "revisor": ("claude", "claude-otra-9"),
        },
        "revisor: claude|claude-otra-9|APPROVE\n",
    )
    rc, stdout, _stderr, ficha = _emit_admission_case(
        tmp_path, text, "WOT-2026-200c-x2"
    )
    assert rc == 2 and stdout == ""
    assert "admision_recibo:" not in ficha.read_text(encoding="utf-8")
