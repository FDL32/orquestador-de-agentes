"""Tests for scripts/flight/promote_private_rules.py (WOT-2026-260d).

CONTRATO (ficha FICHA_WOT-2026-260d.md S.4, un test por clausula del DoD):
  260d-01: la fuente privada se lee fuera del repo y solo en modo lectura.
           MUTANTE: aceptar ruta dentro de repo o escribir la fuente.
  260d-02: la comparacion usa contenido normalizado y clasifica tres estados
           (identica/divergente/faltante). MUTANTE: comparar solo basename.
  260d-03: toda muestra pasa por redaccion antes de persistirse.
           MUTANTE: escribir antes de redactar.
  260d-04: la propuesta usa la puerta existente (reconcile_portable_memory.py)
           y no copia reglas privadas. MUTANTE: copiar texto privado en vez de
           proponer el comando.
  260d-05: se rechazan rutas absolutas sensibles y 'privada'.
           MUTANTE: desactivar el guard de ruta.

Todas las fuentes son fixtures SINTETICOS creados en tmp_path: ningun test lee
ni referencia reglas privadas reales ni rutas de privada/ del repo real.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

import pytest


_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = _ROOT / "scripts" / "flight" / "promote_private_rules.py"
_SPEC = importlib.util.spec_from_file_location("promote_private_rules", _SCRIPT)
ppr = importlib.util.module_from_spec(_SPEC)
sys.modules["promote_private_rules"] = ppr
_SPEC.loader.exec_module(ppr)


# --------------------------------------------------------------------- 260d-01
def test_source_outside_repo_is_accepted_and_never_written(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo_motor"
    repo_root.mkdir()
    source = tmp_path / "external_private_source"
    source.mkdir()
    (source / "regla_sintetica.md").write_text(
        "Regla sintetica: paso unico.\n", encoding="utf-8"
    )

    ppr.assert_safe_source(source, repo_roots=[repo_root])

    before = (source / "regla_sintetica.md").read_text(encoding="utf-8")
    candidates = ppr.read_candidates(source)
    after = (source / "regla_sintetica.md").read_text(encoding="utf-8")

    assert before == after, "la fuente no debe modificarse nunca"
    assert len(candidates) == 1
    assert candidates[0].text == before


def test_source_inside_repo_is_rejected(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo_motor"
    repo_root.mkdir()
    source_inside = repo_root / "copia_fuente"
    source_inside.mkdir()
    (source_inside / "regla_sintetica.md").write_text(
        "Regla sintetica.\n", encoding="utf-8"
    )

    with pytest.raises(ValueError):
        ppr.assert_safe_source(source_inside, repo_roots=[repo_root])


def test_cli_also_protects_canonical_root(tmp_path: Path) -> None:
    # Hallazgo de revision, ronda 2: la fuente privada tampoco puede SER el
    # canon contra el que se compara, aunque este fuera de --repo-root y del
    # motor. main() debe sumar --canonical-root a las raices protegidas.
    canonical_root = tmp_path / "repo_destino_canon"
    canonical_root.mkdir()
    (canonical_root / "AGENTS.md").write_text("Canon.\n", encoding="utf-8")
    source_inside_canon = canonical_root / "copia_fuente"
    source_inside_canon.mkdir()
    (source_inside_canon / "regla_sintetica.md").write_text(
        "Regla sintetica.\n", encoding="utf-8"
    )

    with pytest.raises(ValueError):
        ppr.main(
            [
                "--source",
                str(source_inside_canon),
                "--canonical-root",
                str(canonical_root),
            ]
        )


# --------------------------------------------------------------------- 260d-02
def test_classifies_three_states_by_normalized_content(tmp_path: Path) -> None:
    canonical_root = tmp_path / "canonical"
    canonical_root.mkdir()
    (canonical_root / "AGENTS.md").write_text(
        "Regla X: paso 1\npaso 2\n", encoding="utf-8"
    )
    (canonical_root / "PROJECT.md").write_text(
        "Regla Y: estado actual\n", encoding="utf-8"
    )

    source = tmp_path / "external_private_source"
    source.mkdir()
    # identica salvo espacios/blancos: la normalizacion no debe cambiar el estado.
    (source / "AGENTS.md").write_text(
        "  Regla X: paso 1  \n\n  paso 2\n", encoding="utf-8"
    )
    # divergente: mismo id, contenido distinto.
    (source / "PROJECT.md").write_text("Regla Y: estado DISTINTO\n", encoding="utf-8")
    # faltante: id sin canonico.
    (source / "ghost_rule.md").write_text(
        "Regla Z: no existe en el canon.\n", encoding="utf-8"
    )

    candidates = ppr.read_candidates(source)
    canonical_index = ppr.build_canonical_index(canonical_root)
    results = {c.rule_id: c.estado for c in ppr.classify(candidates, canonical_index)}

    assert results == {
        "AGENTS": "identica",
        "PROJECT": "divergente",
        "ghost_rule": "faltante",
    }


# --------------------------------------------------------------------- 260d-03
def test_redacts_sample_before_persisting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Dos candidatas distinguibles (hallazgo de revision, ronda 2): con una
    # sola candidata, "redact se invoco antes de escribir" no distingue una
    # unica redaccion repetida de una redaccion POR MUESTRA; con dos, el
    # conteo exacto de llamadas y de marcadores desaparecidos si lo exige.
    pii_marker_1 = "contacto.sintetico@ejemplo-privado.test"
    pii_marker_2 = "otro.contacto.sintetico@ejemplo-privado.test"
    candidates = [
        ppr.Candidate(rule_id="r1", text=f"Avisar a {pii_marker_1} si falla."),
        ppr.Candidate(rule_id="r2", text=f"Escalar a {pii_marker_2} si falla."),
    ]
    out_path = tmp_path / "muestra_redactada.json"

    redact_calls: list[str] = []
    real_redact = ppr.redact

    def spy_redact(text: str) -> str:
        redact_calls.append(text)
        return real_redact(text)

    written_before_redact: list[bool] = []
    original_write_text = Path.write_text

    def spy_write_text(self: Path, data: str, encoding: str | None = None) -> int:
        if len(redact_calls) < len(candidates):
            written_before_redact.append(True)
        return original_write_text(self, data, encoding=encoding)

    monkeypatch.setattr(ppr, "redact", spy_redact)
    monkeypatch.setattr(Path, "write_text", spy_write_text)

    ppr.redact_and_persist(candidates, out_path)

    # Correspondencia EXACTA (hallazgo de revision, ronda 2): el conteo solo
    # no distingue "cada texto se redacto una vez" de "un texto se redacto dos
    # veces y el otro ninguna" -- la lista completa, en orden, si lo hace.
    assert redact_calls == [c.text for c in candidates], (
        "redact() debe invocarse exactamente una vez por cada texto de candidata"
    )
    assert not written_before_redact, (
        "se escribio en disco antes de redactar TODAS las muestras"
    )
    content = out_path.read_text(encoding="utf-8")
    assert pii_marker_1 not in content
    assert pii_marker_2 not in content
    assert content.count("***REDACTED***") == 2


# --------------------------------------------------------------------- 260d-01 (--out)
def test_out_cannot_write_inside_source(tmp_path: Path) -> None:
    source = tmp_path / "external_private_source"
    source.mkdir()
    (source / "r1.md").write_text("Regla sintetica.\n", encoding="utf-8")

    with pytest.raises(ValueError):
        ppr.assert_out_not_inside_source(source / "r1.md", source)

    allowed_out = tmp_path / "reporte.json"
    ppr.assert_out_not_inside_source(allowed_out, source)


# --------------------------------------------------------------------- 260d-04
def test_builds_full_promotion_command_without_copying_private_text(
    tmp_path: Path,
) -> None:
    source = tmp_path / "external_private_source"
    source.mkdir()
    private_marker = "TEXTO PRIVADO SINTETICO QUE NUNCA DEBE VIAJAR"
    (source / "r1.md").write_text(private_marker, encoding="utf-8")
    project_root = tmp_path / "destino"
    project_root.mkdir()

    command = ppr.build_promotion_command(
        obs_id="obs-sintetico-260d",
        nivel="portable-destino",
        project_root=project_root,
    )

    # --source de reconcile_portable_memory.py es el worktree de MEMORIA
    # (hallazgo de revision, ronda 2), nunca el directorio de reglas privadas
    # candidatas: str(source) NO debe aparecer en el comando.
    assert "--source" in command and str(ppr._MOTOR_ROOT) in command
    assert str(source) not in command
    assert "--promote-id" in command and "obs-sintetico-260d" in command
    assert "--apply" in command
    assert "--nivel" in command and "portable-destino" in command
    assert "--project-root" in command and str(project_root) in command
    assert not any(private_marker in part for part in command)
    # construir el comando no es ejecutarlo: no debe tener efectos de disco.
    assert list(project_root.iterdir()) == []


# --------------------------------------------------------------------- 260d-05
def test_rejects_privada_and_sensitive_paths_allows_fixture(tmp_path: Path) -> None:
    allowed = tmp_path / "external_ok_source"
    allowed.mkdir()
    ppr.assert_safe_source(allowed, repo_roots=[])

    privada_path = tmp_path / "privada" / "reglas"
    privada_path.mkdir(parents=True)
    with pytest.raises(ValueError):
        ppr.assert_safe_source(privada_path, repo_roots=[])

    secrets_path = tmp_path / "secrets" / "vault"
    secrets_path.mkdir(parents=True)
    with pytest.raises(ValueError):
        ppr.assert_safe_source(secrets_path, repo_roots=[])


# ------------------------------------------------------------ C1 (ronda de cierre)
def test_rejects_symlink_escaping_source(tmp_path: Path) -> None:
    # Hallazgo P38 (ANALISIS_P38_IM397_CO267.md, clase C1): assert_safe_source
    # solo mira el DIRECTORIO fuente; un symlink DENTRO de la fuente que
    # apunte a un fichero FUERA de ella no lo detecta. read_candidates debe
    # rechazar la candidata resuelta, no solo el directorio.
    outside = tmp_path / "privado_externo"
    outside.mkdir()
    target = outside / "secreto.md"
    target.write_text("CONTENIDO PRIVADO QUE NUNCA DEBE LEERSE.\n", encoding="utf-8")

    source = tmp_path / "external_ok_source"
    source.mkdir()
    link = source / "enlace.md"
    try:
        link.symlink_to(target)
    except OSError as exc:
        pytest.skip(f"symlinks no soportados en este entorno: {exc}")

    with pytest.raises(ValueError):
        ppr.read_candidates(source, protected_roots=[])


def test_rejects_hardlink_into_source(tmp_path: Path) -> None:
    # C1: un hard link no tiene "destino" que resolver (resolve() lo trata
    # como un fichero normal); la unica senal observable es st_nlink > 1.
    outside = tmp_path / "privado_externo"
    outside.mkdir()
    target = outside / "secreto.md"
    target.write_text("CONTENIDO PRIVADO QUE NUNCA DEBE LEERSE.\n", encoding="utf-8")

    source = tmp_path / "external_ok_source"
    source.mkdir()
    hardlink = source / "copia_dura.md"
    try:
        os.link(target, hardlink)
    except OSError as exc:
        pytest.skip(f"hard links no soportados en este entorno: {exc}")

    with pytest.raises(ValueError):
        ppr.read_candidates(source, protected_roots=[])


def test_cli_also_protects_project_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # C1: --project-root faltaba entre las raices protegidas en main().
    # El conftest de este repo fuerza tmp_path DENTRO del propio worktree,
    # asi que main() rechazaria cualquier source por el _MOTOR_ROOT real
    # (confundiendo la causa); se parchea _MOTOR_ROOT a una raiz FALSA y
    # separada para que la UNICA razon de rechazo posible sea project_root.
    fake_motor_root = tmp_path / "fake_motor_root"
    fake_motor_root.mkdir()
    monkeypatch.setattr(ppr, "_MOTOR_ROOT", fake_motor_root)

    canonical_root = tmp_path / "canonical"
    canonical_root.mkdir()
    (canonical_root / "AGENTS.md").write_text("Canon.\n", encoding="utf-8")

    project_root = tmp_path / "destino"
    source_inside_project = project_root / "copia_fuente"
    source_inside_project.mkdir(parents=True)
    (source_inside_project / "regla_sintetica.md").write_text(
        "Regla sintetica.\n", encoding="utf-8"
    )

    with pytest.raises(ValueError):
        ppr.main(
            [
                "--source",
                str(source_inside_project),
                "--canonical-root",
                str(canonical_root),
                "--project-root",
                str(project_root),
            ]
        )


# ------------------------------------------------------------ C2 (ronda de cierre)
def test_main_end_to_end_never_leaks_private_marker(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Hallazgo P38, clase C2: ningun test anterior recorria main() de punta a
    # punta; el oraculo era un ayudante interno, no la ruta productiva real
    # que ejecuta el CLI. Misma razon que arriba para parchear _MOTOR_ROOT:
    # tmp_path vive DENTRO de este worktree por el conftest del repo, y sin
    # el parche main() rechazaria la fuente sin ni llegar a clasificar ni
    # redactar nada (falso rechazo, no una prueba real de no-filtrado).
    fake_motor_root = tmp_path / "fake_motor_root"
    fake_motor_root.mkdir()
    monkeypatch.setattr(ppr, "_MOTOR_ROOT", fake_motor_root)

    private_marker = "contacto.privado.sintetico@ejemplo-privado.test"

    canonical_root = tmp_path / "canonical"
    canonical_root.mkdir()
    (canonical_root / "AGENTS.md").write_text("Regla X: paso 1\n", encoding="utf-8")

    source = tmp_path / "external_private_source"
    source.mkdir()
    (source / "AGENTS.md").write_text(
        f"Regla X: paso 1\nContacto de escalado: {private_marker}\n",
        encoding="utf-8",
    )

    project_root = tmp_path / "destino"
    project_root.mkdir()
    out_path = tmp_path / "muestra_redactada.json"

    rc = ppr.main(
        [
            "--source",
            str(source),
            "--canonical-root",
            str(canonical_root),
            "--out",
            str(out_path),
            "--promote-id",
            "obs-sintetico-260d-cierre",
            "--nivel",
            "portable-destino",
            "--project-root",
            str(project_root),
        ]
    )

    assert rc == 0
    stdout = capsys.readouterr().out
    assert private_marker not in stdout
    out_content = out_path.read_text(encoding="utf-8")
    assert private_marker not in out_content
    assert "***REDACTED***" in out_content
