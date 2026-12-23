"""WOT-2026-055q: `run_loop_execution_check` MUERDE cuando hay targets sin gobierno.

La barrera nacio `is_blocking=False` (WOT-2026-040b) porque ningun vuelo emitia
receipts con nonce todavia, y su propio docstring fijaba el criterio de salida:
"el endurecimiento a bloqueante va con el primer vuelo que emita". Ese vuelo ya
emitio (20260812b: nonces, receipts y `loop_execution_targets.txt` con 3 commits),
asi que la rama de FALLO pasa a bloqueante y el cierre aborta.

Estos tests invocan `run_loop_execution_check` REAL sobre fixtures REALES en disco
-- scorecard y emitted_nonces con la forma exacta que escribe `_record_round` /
`emit_nonce`. No se mockea `audit`: un test que reimplementa el criterio pasa
aunque el codigo bajo prueba este roto (patron medido 2026-08-12, 5 veces).

Cobertura del DoD BINARIO del ticket:
  (a) targets presentes + commit sin acreditar -> passed=False, is_blocking=True
  (b) sin targets / targets vacios -> SKIP nombrado, passed=True, no bloqueante
  (c) MUTACION: revertir el flag a False -> cae (a) y SOLO (a)
  (d) CONTROL NEGATIVO: targets con todos los commits acreditados -> pasa
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest


PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
SCRIPTS_DIR = PROJECT_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from prepush_check import (  # noqa: E402
    CheckResult,
    _loop_accreditation_failures,
    run_loop_execution_check,
)


COMMIT = "a" * 40
# `code` exige 4 backend_key DISTINTOS (DEFAULT_MIN_DISTINCT_BACKENDS["code"]).
ACCREDITED_BACKENDS = ("BA10", "BA11", "BA12", "BA13")
ISSUER = "BA01"
NONCE = "N-055q"
TS_EMIT = "2026-08-12T10:00:00+00:00"
TS_ROUND = "2026-08-12T10:05:00+00:00"


def _emitted_row(commit: str = COMMIT) -> dict:
    """Fila con la forma que escribe `emit_nonce`."""
    return {
        "ts": TS_EMIT,
        "issuer_role": "orchestrator",
        "issuer_backend_key": ISSUER,
        "issued_before_ts": TS_EMIT,
        "commit_sha": commit,
        "loop_id": "L900",
        "challenge_nonce": NONCE,
    }


def _round_row(backend: str, commit: str = COMMIT) -> dict:
    """Fila con la forma que escribe `_record_round`, sustantiva (output_chars>0)."""
    return {
        "event": "ronda",
        "commit_sha": commit,
        "backend_key": backend,
        "challenge_nonce": NONCE,
        "ts": TS_ROUND,
        "output_chars": 2134,
        "evidencia": "veredicto de la lente",
    }


def _build_destination(
    root: Path,
    *,
    targets: str | None,
    rounds: list[dict],
    emitted: list[dict],
) -> Path:
    """Destino-rol en disco: ensemble/ + collaboration/. `targets=None` -> sin fichero."""
    ensemble = root / ".agent" / "runtime" / "ensemble"
    ensemble.mkdir(parents=True, exist_ok=True)
    (ensemble / "scorecard.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in rounds), encoding="utf-8"
    )
    (ensemble / "emitted_nonces.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in emitted), encoding="utf-8"
    )
    collaboration = root / ".agent" / "collaboration"
    collaboration.mkdir(parents=True, exist_ok=True)
    if targets is not None:
        (collaboration / "loop_execution_targets.txt").write_text(
            targets, encoding="utf-8"
        )
    return root


# ------------------------------------------------------------------ (a) MUERDE
def test_targets_with_ungoverned_commit_blocks_the_closeout(tmp_path):
    """(a) DoD: targets presentes + commit sin fan-out -> BLOQUEA el cierre.

    Este es el caso que WOT-2026-055q declara evadible: el vuelo 20260812b
    recorrio TODO el pipeline sin un solo bucle 1->9->2 y nada mecanico lo
    impidio. Con la barrera endurecida, `is_blocking=True` hace que
    `_print_results` marque `blocking_failed` (prepush_check.py:2008).

    MUTACION QUE LO MATA: revertir esa rama a `is_blocking=False`.
    """
    root = _build_destination(
        tmp_path, targets=f"{COMMIT} code\n", rounds=[], emitted=[]
    )
    result = run_loop_execution_check(root)

    assert result.passed is False, result.output
    assert result.is_blocking is True, (
        "un commit declarado en targets y SIN fan-out acreditado debe ABORTAR el "
        f"cierre, no avisar: {result.output}"
    )
    assert result.skipped is False, "esto es un FALLO medido, no un salto"
    assert COMMIT in result.output


def test_partial_fanout_below_minimum_also_blocks(tmp_path):
    """(a-bis) El bucle DEGRADADO tambien muerde: 3 lentes distintas < N=4 para code.

    El vector que muerde de verdad no es "cero rondas" sino el fan-out degradado.
    """
    root = _build_destination(
        tmp_path,
        targets=f"{COMMIT} code\n",
        rounds=[_round_row(bk) for bk in ACCREDITED_BACKENDS[:3]],
        emitted=[_emitted_row()],
    )
    result = run_loop_execution_check(root)

    assert result.passed is False, result.output
    assert result.is_blocking is True, result.output


# ------------------------------------------------- (b) SKIP sigue no-bloqueante
def test_no_targets_file_skips_without_blocking(tmp_path):
    """(b) DoD: sin fichero de targets, SKIP NOMBRADO y NO bloqueante.

    Backward-compat deliberada: un vuelo de solo-docs que no declara targets no
    puede heredar un falso-rojo. El SKIP lleva `skipped=True` para que el informe
    de cierre lo distinga de un gate cumplido -- un `[OK]` a secas los hacia
    identicos (docstring de `CheckResult`).
    """
    root = _build_destination(tmp_path, targets=None, rounds=[], emitted=[])
    result = run_loop_execution_check(root)

    assert result.passed is True
    assert result.is_blocking is False
    assert result.skipped is True, (
        "un SKIP que no se declara `skipped` se imprime como gate cumplido"
    )
    assert "SKIP" in result.output


def test_empty_targets_file_skips_without_blocking(tmp_path):
    """(b-bis) Fichero presente pero sin commits declarados: mismo trato."""
    root = _build_destination(
        tmp_path, targets="# solo un comentario\n\n", rounds=[], emitted=[]
    )
    result = run_loop_execution_check(root)

    assert result.passed is True
    assert result.is_blocking is False
    assert result.skipped is True
    assert "SKIP" in result.output


# --------------------------------------------------------- (d) CONTROL NEGATIVO
def test_fully_accredited_flight_passes_without_aborting(tmp_path):
    """(d) DoD: targets con TODOS los commits acreditados pasa sin abortar.

    Sin este control, endurecer el flag seria indistinguible de romper la rama
    verde: un check que bloquea SIEMPRE tambien satisface (a).
    """
    root = _build_destination(
        tmp_path,
        targets=f"{COMMIT} code\n",
        rounds=[_round_row(bk) for bk in ACCREDITED_BACKENDS],
        emitted=[_emitted_row()],
    )
    result = run_loop_execution_check(root)

    assert result.passed is True, result.output
    assert result.skipped is False, "se ejecuto y acredito: no es un salto"
    assert "1 commit(s)" in result.output


# ------------------------------------------------ WOT-2026-059b (fail-closed x repo)
def _make_motor_repo(root: Path) -> str:
    """Crea un repo git en `root` y devuelve el SHA REAL de HEAD (barrera resuelta
    contra un repo, no contra una cadena)."""
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(
        ["git", "-C", str(root), "config", "user.email", "test@localhost"], check=True
    )
    subprocess.run(["git", "-C", str(root), "config", "user.name", "test"], check=True)
    (root / "seed.txt").write_text("seed", encoding="utf-8")
    subprocess.run(["git", "-C", str(root), "add", "seed.txt"], check=True)
    subprocess.run(
        ["git", "-C", str(root), "commit", "-qm", "seed"], check=True, cwd=str(root)
    )
    out = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    )
    return out.stdout.strip()


def _make_equivalent_motor(root: Path) -> tuple[str, str]:
    """Repo real con S y T equivalentes sobre una base que cambio otro fichero."""
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(
        ["git", "-C", str(root), "config", "user.email", "test@localhost"], check=True
    )
    subprocess.run(["git", "-C", str(root), "config", "user.name", "test"], check=True)

    def commit(message: str) -> str:
        subprocess.run(["git", "-C", str(root), "add", "--all"], check=True)
        subprocess.run(["git", "-C", str(root), "commit", "-qm", message], check=True)
        return subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    (root / "change.txt").write_text("old\n", encoding="utf-8")
    (root / "other.txt").write_text("a\n", encoding="utf-8")
    base = commit("WOT-2026-901a: base")
    subprocess.run(
        ["git", "-C", str(root), "checkout", "-qb", "source", base], check=True
    )
    (root / "change.txt").write_text("new\n", encoding="utf-8")
    source = commit("WOT-2026-246e: change")
    subprocess.run(
        ["git", "-C", str(root), "checkout", "-q", "-b", "target", base], check=True
    )
    (root / "other.txt").write_text("b\n", encoding="utf-8")
    commit("WOT-2026-902b: other")
    subprocess.run(
        ["git", "-C", str(root), "cherry-pick", source],
        capture_output=True,
        check=True,
    )
    target = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    return source, target


def _link_motor(dest: Path, motor: Path) -> Path:
    """Escribe el motor_destination_link.json que `resolve_motor_root` lee."""
    cfg = dest / ".agent" / "config"
    cfg.mkdir(parents=True, exist_ok=True)
    (cfg / "motor_destination_link.json").write_text(
        json.dumps({"motor_root": str(motor)}), encoding="utf-8"
    )
    return dest


def _eq_prepush(tmp_path, donde, backends) -> tuple[CheckResult, str, str]:
    motor = tmp_path / "motor"
    source, target = _make_equivalent_motor(motor)
    dest = _link_motor(tmp_path / "dest", motor)
    if donde not in {"s", "t"}:
        raise ValueError(f"donde invalido: {donde}")
    commit = source if donde == "s" else target
    rounds = [
        {**_round_row(backend, commit=commit), "loop_id": "L900"}
        for backend in backends
    ]
    _build_destination(
        dest,
        targets=f"{target} documentation loop=L900\n",
        rounds=rounds,
        emitted=[_emitted_row(commit=commit)],
    )
    return run_loop_execution_check(dest), source, target


def test_246e_e05_prepush_verde_imprime_la_equivalencia(tmp_path):
    result, source, target = _eq_prepush(tmp_path, "s", ["BA10", "BA11"])
    assert result.passed is True
    assert result.skipped is False
    for backend in ("BA10", "BA11"):
        line = f"EQUIVALENCIA {target} <- {source}: {backend}"
        assert result.output.count(line) == 1


def test_246e_e05_prepush_rojo_imprime_la_equivalencia(tmp_path):
    result, source, target = _eq_prepush(tmp_path, "s", ["BA10"])
    assert result.passed is False
    assert result.is_blocking is True
    assert f"EQUIVALENCIA {target} <- {source}: BA10" in result.output


def test_246e_e05_prepush_sin_equivalencia_no_la_nombra(tmp_path):
    result, _source, _target = _eq_prepush(tmp_path, "t", ["BA10", "BA11"])
    assert result.passed is True
    assert "EQUIVALENCIA" not in result.output


@pytest.mark.parametrize("backends", [["BA10", "BA11"], ["BA10"]], ids=["dos", "una"])
def test_246e_e06_prepush_igual_que_emitida_sobre_t(tmp_path, backends):
    source_result, _source, source_target = _eq_prepush(
        tmp_path / "source-world", "s", backends
    )
    target_result, _target_source, target_target = _eq_prepush(
        tmp_path / "target-world", "t", backends
    )

    def normalized(result, target):
        lines = [
            line.replace(target, "<T>")
            for line in result.output.splitlines()
            if "EQUIVALENCIA" not in line
        ]
        return "\n".join(lines)

    assert source_result.passed == target_result.passed
    assert source_result.is_blocking == target_result.is_blocking
    assert source_result.skipped == target_result.skipped
    assert normalized(source_result, source_target) == normalized(
        target_result, target_target
    )


def test_246e_loop_accreditation_failures_solo_devuelve_fallos(tmp_path):
    result, source, target = _eq_prepush(tmp_path, "s", ["BA10", "BA11"])
    assert result.passed is True
    verdicts = []
    failures = _loop_accreditation_failures(
        tmp_path / "dest",
        [target],
        {target: "documentation"},
        motor_root=tmp_path / "motor",
        veredictos=verdicts,
    )
    assert failures == []
    assert verdicts[0]["equivalentes"][0]["commit_sha"] == source


def test_246e_loop_accreditation_failures_usa_la_raiz_recibida(tmp_path):
    _result, _source, target = _eq_prepush(tmp_path, "s", ["BA10", "BA11"])
    empty_motor = tmp_path / "empty-motor"
    subprocess.run(["git", "init", "-q", str(empty_motor)], check=True)
    verdicts = []
    failures = _loop_accreditation_failures(
        tmp_path / "dest",
        [target],
        {target: "documentation"},
        motor_root=empty_motor,
        veredictos=verdicts,
    )
    assert len(failures) == 1
    assert failures[0].get("equivalentes") == []


def test_targets_citing_unresolvable_sha_fail_closed(tmp_path):
    """WOT-2026-059b (a/c): un target cuyo SHA no resuelve en el MOTOR -> FALLA cerrado.

    Medido 2026-08-25: `3128e85` existia en el DESTINO (rc=0) pero no en el MOTOR
    (rc=128), y la barrera lo contaba como acreditado. Sin esta rama, un vuelo hereda
    la acreditacion de commits ajenos, incluso inexistentes en el repo contra el que la
    barrera se resuelve.

    MUTACION QUE LA MATA: retirar el bloque de validacion contra el motor -> este
    test cae (el sha inexistente pasa y acredita).
    """
    motor = tmp_path / "motor"
    _make_motor_repo(motor)
    dest = _link_motor(tmp_path / "dest", motor)
    ghost = "f" * 40
    _build_destination(dest, targets=f"{ghost} code\n", rounds=[], emitted=[])

    result = run_loop_execution_check(dest)

    assert result.passed is False, result.output
    assert result.is_blocking is True, (
        "un target que no resuelve a ningun commit del motor debe ABORTAR el cierre, "
        f"no acreditar por herencia: {result.output}"
    )
    assert ghost in result.output, "debe NOMBRAR el sha no resoluble"
    assert "059b" in result.output


def test_real_flight_commit_passes_with_motor_link(tmp_path):
    """WOT-2026-059b (d): control negativo -- con motor link y un sha REAL + acreditado
    pasa igual que sin el link. Sin esto, endurecer la barrera seria indistinguible de
    romper la rama verde."""
    motor = tmp_path / "motor"
    real_sha = _make_motor_repo(motor)
    dest = _link_motor(tmp_path / "dest", motor)
    _build_destination(
        dest,
        targets=f"{real_sha} code\n",
        rounds=[_round_row(bk, commit=real_sha) for bk in ACCREDITED_BACKENDS],
        emitted=[_emitted_row(commit=real_sha)],
    )

    result = run_loop_execution_check(dest)

    assert result.passed is True, result.output
    assert result.skipped is False, "se ejecuto y acredito: no es un salto"
    assert "1 commit(s)" in result.output
    assert "059b" not in result.output or "no resuelve" not in result.output


# ---------------------------------------------------------------------------
# WOT-2026-059b (follow-up del bucle L970): un fallo de INFRAESTRUCTURA al
# ejecutar git (OSError, timeout) colapsaba en la MISMA rama que "el sha no
# existe", y el mensaje afirmaba "target(s) cuyo SHA no resuelve a un commit del
# MOTOR". Un sha REAL bloqueaba un cierre legitimo con una causa FALSA.
#
# Es la misma doctrina que el propio 059b implanta para el motor no resoluble
# ("None es desconocido, no invalido", `if motor_root is None: return []`):
# un DESCONOCIDO no puede reportarse como INVALIDO.
# ---------------------------------------------------------------------------


def test_059b_git_failure_is_not_reported_as_unresolvable_sha(tmp_path, monkeypatch):
    """ROJO sin el fix: con git roto, un sha REAL sale como no-resoluble.

    Degradar a "no se pudo comprobar" es correcto; afirmar que el sha no existe
    cuando no se llego a mirarlo es un falso-rojo con causa mal nombrada.
    """
    import scripts.prepush_check as pc

    real_sha = "0826b521a1e115e77d6c06d12be7819f4de93156"
    # El motor DEBE resolver, o el early-return `motor_root is None -> []` daria
    # un verde por la razon equivocada (medido: el test pasaba sin el fix).
    import runtime.motor_link as ml

    monkeypatch.setattr(ml, "resolve_motor_root", lambda _p: tmp_path)

    def _boom(*_a, **_k):
        raise OSError("git no disponible (simulado)")

    monkeypatch.setattr(pc.subprocess, "run", _boom)

    out = pc._unresolvable_target_shas(tmp_path, [real_sha])

    assert out == [], (
        "un fallo de INFRAESTRUCTURA (git no ejecutable) NO puede clasificarse "
        f"como 'el sha no resuelve': degrada a desconocido. Salio: {out}"
    )


# ---------------------------------------------------------------------------
# CTL-2026-027b (D1/D3/D5): la resolucion de raiz es POR ORIGEN, no por una raiz
# fija. La barrera WOT-2026-059b NO se relaja: un sha que no existe en NINGUNA
# raiz sigue siendo irresoluble. El corpus real es MIXTO-ORIGEN (medido
# 2026-09-02): 7x solo-destino y `d0699ad2` solo-motor, que prueba ambas
# direcciones.
# ---------------------------------------------------------------------------


def _commit_in_repo(root: Path, marker: str) -> str:
    """Crea un repo git en `root` con un commit y devuelve su SHA real."""
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(
        ["git", "-C", str(root), "config", "user.email", "test@localhost"],
        check=True,
    )
    subprocess.run(["git", "-C", str(root), "config", "user.name", "test"], check=True)
    (root / marker).write_text(marker, encoding="utf-8")
    subprocess.run(["git", "-C", str(root), "add", marker], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", marker], check=True)
    out = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    )
    return out.stdout.strip()


def test_unresolvable_target_shas_resolves_against_home_root(tmp_path):
    """D1 (CTL-2026-027b): un sha que existe SOLO en el destino deja de ser hallazgo.

    El corpus real es MIXTO-ORIGEN: 7x CTL-2026-024k/025d existen solo en el
    destino y `d0699ad2` (WOT-2026-042m) solo en el motor. La barrera se
    resolvia contra una raiz FIJA (el motor) y los 7 abortaban el cierre.

    MUTACION QUE LA MATA: volver a resolver contra una raiz fija -> este test
    cae con el sha del destino en la lista.
    """
    import scripts.prepush_check as pc

    motor = tmp_path / "motor"
    motor_sha = _make_motor_repo(motor)
    dest = _link_motor(tmp_path / "dest", motor)
    dest_sha = _commit_in_repo(dest, "dest-seed.txt")

    out = pc._unresolvable_target_shas(dest, [dest_sha])
    assert out == [], f"un sha que SOLO existe en el destino no es hallazgo: {out}"
    out = pc._unresolvable_target_shas(dest, [motor_sha])
    assert out == [], f"un sha del motor no es hallazgo: {out}"
    out = pc._unresolvable_target_shas(dest, [dest_sha, motor_sha])
    assert out == [], f"corpus mixto-origen sin hallazgos: {out}"


def test_unresolvable_target_shas_keeps_ghost_sha_fail_closed(tmp_path):
    """D3 (CTL-2026-027b): un sha inexistente en AMBAS raices sigue marcandose
    como irresoluble -- la relajacion de raiz no relaja el fail-closed."""
    import scripts.prepush_check as pc

    motor = tmp_path / "motor"
    _make_motor_repo(motor)
    dest = _link_motor(tmp_path / "dest", motor)
    _commit_in_repo(dest, "dest-seed.txt")
    ghost = "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef"

    out = pc._unresolvable_target_shas(dest, [ghost])

    assert out == [ghost], (
        "un sha que no existe en NINGUNA raiz sigue abortando el cierre "
        f"(WOT-2026-059b intacto): {out}"
    )


def test_destino_sha_without_governance_still_blocks_the_closeout(tmp_path):
    """D5 (CTL-2026-027b, POR EFECTO): tras D1 la barrera SIGUE abortando ante un
    target cuyo gobierno no esta acreditado -- ahora por la rama 2 (fan-out
    1->9->2), que es OTRO problema declarado como follow-up, no este ticket.

    El sha solo-destino es exactamente el caso del CG aceptado del ciclo 1: se
    mide POR EFECTO (`is_blocking=True` sobre un target sin gobierno) y nunca
    por derivacion de `delivery_authority`. El test demuestra que el mensaje de
    shas irresolubles desaparece (D2) y que la barrera NO se abre (D5).
    """
    motor = tmp_path / "motor"
    _make_motor_repo(motor)
    dest = _link_motor(tmp_path / "dest", motor)
    dest_sha = _commit_in_repo(dest, "dest-seed.txt")
    _build_destination(dest, targets=f"{dest_sha} code\n", rounds=[], emitted=[])

    result = run_loop_execution_check(dest)

    assert result.passed is False, result.output
    assert result.is_blocking is True, (
        "un target cuyo gobierno no esta acreditado debe ABORTAR el cierre tras "
        f"D1, no dejar de bloquear: {result.output}"
    )
    assert "fan-out" in result.output, (
        "tras D1 el bloqueo debe venir de la rama de ACREDITACION, no del mensaje "
        f"de shas irresolubles (que debe haber desaparecido): {result.output}"
    )


# ---------------------------------------------------------------------------
# S1B item 2: el lector honra el `loop_id` opcional de `loop_execution_targets.txt`
# ---------------------------------------------------------------------------


def _emitted_for(commit: str, nonce: str, loop: str) -> dict:
    """Fila de emision con la forma de `emit_nonce`, parametrizada."""
    row = _emitted_row(commit)
    row["challenge_nonce"] = nonce
    row["loop_id"] = loop
    return row


def _round_for(backend: str, nonce: str, loop: str, commit: str = COMMIT) -> dict:
    """Fila de ronda con la forma de `_record_round`, parametrizada."""
    row = _round_row(backend, commit)
    row["challenge_nonce"] = nonce
    row["loop_id"] = loop
    return row


def test_targets_line_with_loop_token_filters_the_fanout(tmp_path):
    """S1B item 2: la linea `sha dtype loop=<id>` filtra el bucle a ESE loop_id.

    Defecto medido 2026-09-07 sobre el destino real: L730 y L731 comparten
    `c54b9deb...` (dos bucles sobre DOCUMENTOS distintos) y el lector solo
    pasaba shas, asi que la acreditacion de uno tomaba lentes del otro.
    Fixture: L-A acreditado (4 lentes) y L-B degradado (1 lente) sobre el
    MISMO sha; la linea con `loop=L-B` debe ver SOLO L-B -> RED.

    MUTACION: retirar el pase de `loop_id` al audit devuelve la fusion ->
    el veredicto pasa a verde y este test cae.
    """
    emitted = [
        _emitted_for(COMMIT, "NA", "L-A"),
        _emitted_for(COMMIT, "NB", "L-B"),
    ]
    rounds = [_round_for(bk, "NA", "L-A") for bk in ACCREDITED_BACKENDS] + [
        _round_for("BA14", "NB", "L-B")
    ]
    root = _build_destination(
        tmp_path, targets=f"{COMMIT} code loop=L-B\n", rounds=rounds, emitted=emitted
    )
    result = run_loop_execution_check(root)

    assert result.passed is False, (
        "con `loop=L-B` el bucle declarado SOLO tiene 1 lente (< N=4 de code): "
        f"el veredicto no puede tomar lentes de L-A: {result.output}"
    )
    assert result.is_blocking is True, result.output


def test_targets_without_loop_token_keeps_the_old_verdict(tmp_path):
    """S1B item 2 (RETROCOMPAT obligatoria): el formato viejo `sha[ dtype]` sigue
    valiendo y NO cambia de veredicto. Con el MISMO corpus del test anterior,
    quitar el token `loop=` restaura el comportamiento de hoy: la acreditacion
    mira el sha sin filtro de bucle y alcanza N (L-A aporta 4 lentes). Un
    fichero en formato viejo no cambia de veredicto."""
    emitted = [
        _emitted_for(COMMIT, "NA", "L-A"),
        _emitted_for(COMMIT, "NB", "L-B"),
    ]
    rounds = [_round_for(bk, "NA", "L-A") for bk in ACCREDITED_BACKENDS] + [
        _round_for("BA14", "NB", "L-B")
    ]
    root = _build_destination(
        tmp_path, targets=f"{COMMIT} code\n", rounds=rounds, emitted=emitted
    )
    result = run_loop_execution_check(root)

    assert result.passed is True, (
        "sin token `loop=` el lector es identico al de hoy: el mismo corpus "
        f"que hoy acredita debe seguir acreditando: {result.output}"
    )
    assert result.skipped is False, result.output


# ---------------------------------------------------------------------------
# WOT-2026-058o: procedencia `source=session-close` y rechazo del target
# inauditable (sin procedencia Y ya publicado en origin/main).
# ---------------------------------------------------------------------------


def _make_published_motor_repo(motor: Path, origin: Path) -> str:
    """Repo motor con origin/main REAL: seed commit + push a un bare origin.

    `git merge-base --is-ancestor <sha> origin/main` necesita el
    remote-tracking ref `origin/main`; un push a un bare repo lo produce
    exactamente igual que un fetch de produccion (fixture realista del DoD).
    """
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    subprocess.run(["git", "init", "-q", str(motor)], check=True)
    subprocess.run(
        ["git", "-C", str(motor), "config", "user.email", "test@localhost"], check=True
    )
    subprocess.run(["git", "-C", str(motor), "config", "user.name", "test"], check=True)
    (motor / "seed.txt").write_text("seed", encoding="utf-8")
    subprocess.run(["git", "-C", str(motor), "add", "seed.txt"], check=True)
    subprocess.run(["git", "-C", str(motor), "commit", "-qm", "seed"], check=True)
    subprocess.run(["git", "-C", str(motor), "branch", "-M", "main"], check=True)
    subprocess.run(
        ["git", "-C", str(motor), "remote", "add", "origin", str(origin)], check=True
    )
    subprocess.run(
        ["git", "-C", str(motor), "push", "-q", "origin", "main"], check=True
    )
    out = subprocess.run(
        ["git", "-C", str(motor), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    )
    return out.stdout.strip()


def _motor_head(motor: Path) -> str:
    """SHA real de HEAD del repo dado."""
    out = subprocess.run(
        ["git", "-C", str(motor), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    )
    return out.stdout.strip()


def test_parser_honors_source_token_and_keeps_old_format():
    """WOT-2026-058o (parser defensivo): el token `source=<v>` se captura en
    cualquier posicion sin romper el formato viejo `sha[ dtype]`; un token
    sin prefijo conocido sigue siendo deliverable_type."""
    import scripts.prepush_check as pc

    shas, dtypes, loops, sources, _declared, _phases, _authorities = (
        pc._parse_loop_execution_targets(
            "abc code loop=L1 source=session-close\n"
            "def docs\n"
            "ghi code source=otro\n"
            "jkl source=session-close loop=L2 documentation\n"
        )
    )
    assert shas == ["abc", "def", "ghi", "jkl"]
    assert dtypes == {
        "abc": "code",
        "def": "docs",
        "ghi": "code",
        "jkl": "documentation",
    }
    assert loops == {"abc": "L1", "jkl": "L2"}
    assert sources == {"abc": "session-close", "ghi": "otro", "jkl": "session-close"}


def test_parser_honors_declared_phase_and_delivery_authority():
    """O1: target metadata must reach the checker without guessing it."""
    import scripts.prepush_check as pc

    shas, _dtypes, _loops, _sources, _declared, phases, authorities = (
        pc._parse_loop_execution_targets(
            "abc code phase=MANAGER_REVIEW delivery_authority=repo_motor "
            "source=session-close\n"
        )
    )

    assert shas == ["abc"]
    assert phases == {"abc": "MANAGER_REVIEW"}
    assert authorities == {"abc": "repo_motor"}


def test_partial_coverage_metadata_does_not_attribute_declared_coverage(tmp_path):
    """O1: one coverage token without its pair must fall back to strict legacy."""
    root = _build_destination(
        tmp_path,
        targets=f"{COMMIT} code phase=MANAGER_REVIEW\n",
        rounds=[_round_row("BA03"), _round_row("BA07")],
        emitted=[_emitted_row()],
    )

    result = run_loop_execution_check(root)

    assert result.passed is False, result.output
    assert result.is_blocking is True, result.output
    assert "2/4" in result.output, result.output


def test_published_target_without_provenance_blocks_even_if_accredited(tmp_path):
    """WOT-2026-058o (d) MUTATION: un target a MANO (sin `source=session-close`)
    que cita un commit YA publicado en origin/main debe CAER por la rama de
    procedencia, AUNQUE su fan-out de gobierno este acreditado.

    ROJO sin la rama nueva (el corpus acreditado daria passed=True); VERDE con
    ella. MUTACION QUE LA MATA: retirar el bloque de procedencia en
    `run_loop_execution_check` -> este test cae (el target publicado pasa).
    """
    motor = tmp_path / "motor"
    published_sha = _make_published_motor_repo(motor, tmp_path / "origin.git")
    dest = _link_motor(tmp_path / "dest", motor)
    root = _build_destination(
        dest,
        targets=f"{published_sha} code\n",
        rounds=[_round_row(bk, commit=published_sha) for bk in ACCREDITED_BACKENDS],
        emitted=[_emitted_row(commit=published_sha)],
    )

    result = run_loop_execution_check(root)

    assert result.passed is False, result.output
    assert result.is_blocking is True, (
        "un target sin procedencia que cita un commit ya en origin/main es "
        f"inauditable por construccion: debe ABORTAR el cierre: {result.output}"
    )
    assert result.skipped is False, "esto es un RECHAZO medido, no un salto"
    assert published_sha in result.output, "debe NOMBRAR el sha publicado"
    assert "origin/main" in result.output, result.output
    assert "session-close" in result.output, result.output


def test_published_target_with_session_close_provenance_still_passes(tmp_path):
    """WOT-2026-058o (d) espejo VERDE: el MISMO target publicado, ahora con el
    token `source=session-close` (la forma exacta que escribe el cierre), pasa
    igual que hoy -- la acreditacion decide, la procedencia no añade friccion."""
    motor = tmp_path / "motor"
    published_sha = _make_published_motor_repo(motor, tmp_path / "origin.git")
    dest = _link_motor(tmp_path / "dest", motor)
    root = _build_destination(
        dest,
        targets=f"{published_sha} code source=session-close\n",
        rounds=[_round_row(bk, commit=published_sha) for bk in ACCREDITED_BACKENDS],
        emitted=[_emitted_row(commit=published_sha)],
    )

    result = run_loop_execution_check(root)

    assert result.passed is True, result.output
    assert result.skipped is False, "se ejecuto y acredito: no es un salto"
    assert "1 commit(s)" in result.output


def test_unpublished_manual_target_falls_through_to_accreditation(tmp_path):
    """WOT-2026-058o CONTROL NEGATIVO del DoD (b): una linea a mano SIN token
    cuyo commit SIGUE sin publicar (vuelo legitimo en curso) NO se rechaza por
    la rama de procedencia -- cae (o pasa) por el fan-out de gobierno de
    siempre, con su mensaje, no por el de origin/main."""
    motor = tmp_path / "motor"
    _make_published_motor_repo(motor, tmp_path / "origin.git")
    (motor / "late.txt").write_text("late", encoding="utf-8")
    subprocess.run(["git", "-C", str(motor), "add", "late.txt"], check=True)
    subprocess.run(["git", "-C", str(motor), "commit", "-qm", "late"], check=True)
    unpublished_sha = _motor_head(motor)
    dest = _link_motor(tmp_path / "dest", motor)
    root = _build_destination(
        dest, targets=f"{unpublished_sha} code\n", rounds=[], emitted=[]
    )

    result = run_loop_execution_check(root)

    assert result.passed is False, result.output
    assert result.is_blocking is True, result.output
    assert "fan-out" in result.output, (
        "sin publicar, el rechazo debe venir de la ACREDITACION (fan-out), "
        f"no de la rama de procedencia: {result.output}"
    )
    assert "origin/main" not in result.output, result.output
