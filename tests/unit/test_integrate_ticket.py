"""WOT-2026-143a (DoD 2): `scripts/flight/integrate_ticket.py` y el paso de cierre
`integration_receipts`.

Sin mocks del git ni del audit: repos git REALES (motor con una rama candidata en un
worktree propio, destino aparte con scorecard/emitted sinteticos con la forma real). Cada
rama del wrapper tiene su control: el mismo mundo con evidencia integra, sin ella no.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple

import pytest


_MOTOR_ROOT = Path(__file__).resolve().parents[2]
if str(_MOTOR_ROOT) not in sys.path:
    sys.path.insert(0, str(_MOTOR_ROOT))

from scripts import (  # noqa: E402
    check_backlog_admission as cba,
    check_loop_execution as cle,
    prepush_check as pp,
)
from scripts.closeout_steps import gates  # noqa: E402
from scripts.flight import (  # noqa: E402
    integrate_ticket as it,
    resolver_asignacion as resolver,
    review_level,
    verify_user_authorization as vua,
)
from scripts.prefix_resolver import _git_env_without_repo_identity  # noqa: E402
from scripts.session_closeout import StepResult  # noqa: E402

from tests.unit.test_resolver_asignacion import panel_con_sonnet_200b  # noqa: E402


TICKET = "WOT-2026-999z"
WRAPPER = _MOTOR_ROOT / "scripts" / "flight" / "integrate_ticket.py"
_TS_EMIT = "2026-10-11T10:00:00+00:00"
_TS_ROUND = "2026-10-11T10:05:00+00:00"
_AWS_SYNTHETIC_SECRET = (
    "AKIAABCD1234EFGH5678\n"
    + chr(45) * 5
    + "BEGIN "
    + "RSA PRIVATE KEY"
    + chr(45) * 5
    + "\nMIIEowIBAAKCAQEA"
    + ("Zm9vYmFyMTIzNDU2Nzg5" * 3)
    + "\n"
    + chr(45) * 5
    + "END "
    + "RSA PRIVATE KEY"
    + chr(45) * 5
    + "\n"
)


@pytest.fixture(autouse=True)
def _stub_ticket_gitleaks_for_legacy_tests(request, monkeypatch):
    """Aísla los tests históricos del binario y de la configuración Gitleaks."""
    if request.node.get_closest_marker("integration") is not None:
        return
    monkeypatch.setattr(
        it,
        "ticket_window_gitleaks_gate",
        lambda *_args, **_kwargs: vua.Decision(True, "gitleaks-clean"),
        raising=False,
    )


@pytest.fixture(autouse=True)
def _short_tempdir_for_resultant_tree_checkout(monkeypatch):
    """`tests/conftest.py::_project_temp_environment` redirige TEMP/TMP/TMPDIR y
    `tempfile.tempdir` a `tests/sandbox/test_runtime/session_<pid>` (hermetico,
    pero >53 chars) para TODA la sesion de pytest. `_resultant_tree_checkout`
    (WOT-2026-428a) exige un checkout de prefijo corto (WOT-2026-109d); fuera
    de pytest (`integrate_ticket.py` como subproceso real) `tempfile.gettempdir()`
    ya es corto. Restauramos ese valor real -- para el proceso Y para el
    subproceso que `_run()` lanza -- solo durante cada test de este fichero.
    """
    from tests.conftest import REAL_SYSTEM_TEMP

    real_temp = str(REAL_SYSTEM_TEMP)
    monkeypatch.setattr(tempfile, "tempdir", real_temp)
    monkeypatch.setenv("TEMP", real_temp)
    monkeypatch.setenv("TMP", real_temp)
    monkeypatch.setenv("TMPDIR", real_temp)


def _derive_evidence_backend_keys() -> tuple[str, str]:
    """Deriva 2 backend_keys elegibles reales desde agents.json en vez de
    hardcodearlos: eligible_coverage cambia (render_asignaciones.py --apply
    la regenera) y un par fijo queda obsoleto sin que el test lo note."""
    agents_path = _MOTOR_ROOT / ".agent" / "config" / "agents.json"
    data = json.loads(agents_path.read_text(encoding="utf-8"))
    coverage = (
        data.get("ensemble_registry", {})
        .get("eligible_coverage", {})
        .get("MANAGER_REVIEW:repo_motor", {})
    )
    keys = sorted(coverage.get("backend_keys", []))
    if len(keys) < 2:
        raise RuntimeError(
            "eligible_coverage.MANAGER_REVIEW:repo_motor.backend_keys tiene "
            f"menos de 2 claves elegibles: {keys!r}"
        )
    return (keys[0], keys[1])


EVIDENCE_BACKEND_KEYS: tuple[str, ...] = _derive_evidence_backend_keys()


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(repo: Path, rel: str, content: str, message: str) -> str:
    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / rel).write_text(content, encoding="utf-8")
    _git(repo, "add", "--", rel)
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


@dataclass
class World:
    motor: Path
    cand: Path
    destino: Path
    base: str
    tip: str


def _write_evidence(destino: Path, sha: str) -> None:
    ensemble = destino / ".agent" / "runtime" / "ensemble"
    ensemble.mkdir(parents=True, exist_ok=True)
    rows = [
        {
            "event": "ronda",
            "commit_sha": sha,
            "backend_key": bk,
            "challenge_nonce": "N-143a",
            "ts": _TS_ROUND,
            "output_chars": 2134,
            "evidencia": "veredicto de la lente",
        }
        for bk in EVIDENCE_BACKEND_KEYS
    ]
    (ensemble / "scorecard.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8"
    )
    emitted = {
        "ts": _TS_EMIT,
        "issuer_role": "orchestrator",
        "issuer_backend_key": "BA01",
        "issued_before_ts": _TS_EMIT,
        "commit_sha": sha,
        "loop_id": "L143",
        "challenge_nonce": "N-143a",
    }
    (ensemble / "emitted_nonces.jsonl").write_text(
        json.dumps(emitted) + "\n", encoding="utf-8"
    )


def _assert_keys_eligible(keys: tuple[str, ...], agents_data: dict[str, Any]) -> None:
    coverage = (
        agents_data.get("ensemble_registry", {})
        .get("eligible_coverage", {})
        .get("MANAGER_REVIEW:repo_motor", {})
    )
    eligible = set(coverage.get("backend_keys", []))
    for k in keys:
        assert k in eligible, f"backend_key {k} no es elegible en {eligible}"


def test_evidence_fixture_backend_keys_are_eligible_in_agents_json() -> None:
    agents_path = (
        Path(__file__).resolve().parents[2] / ".agent" / "config" / "agents.json"
    )
    data = json.loads(agents_path.read_text(encoding="utf-8"))
    _assert_keys_eligible(EVIDENCE_BACKEND_KEYS, data)


def test_mutation_evidence_fixture_ineligible_keys_raise_error() -> None:
    agents_path = (
        Path(__file__).resolve().parents[2] / ".agent" / "config" / "agents.json"
    )
    data = json.loads(agents_path.read_text(encoding="utf-8"))
    registry = data.get("ensemble_registry", {})
    all_keys = set(registry.get("backend_keys", {}).keys())
    eligible = set(
        registry.get("eligible_coverage", {})
        .get("MANAGER_REVIEW:repo_motor", {})
        .get("backend_keys", [])
    )
    ineligible_candidates = sorted(all_keys - eligible)
    assert ineligible_candidates, (
        "no hay ninguna clave en ensemble_registry.backend_keys fuera del "
        "conjunto elegible para construir el negativo"
    )
    ineligible_key = ineligible_candidates[0]
    with pytest.raises(AssertionError):
        _assert_keys_eligible((EVIDENCE_BACKEND_KEYS[0], ineligible_key), data)


def _build_world(
    root: Path,
    *,
    views: bool,
    stale_views: bool,
    ticket_payload: str | None,
    base_secret: str | None,
    source_content: str,
    extra_base_files: dict[str, str] | None,
) -> tuple[str, str]:
    """Motor (rama del vuelo) + worktree candidato con 2 commits del ticket + destino.

    Before: root is an empty directory for a toy integration world.
    During: build the motor, candidate worktree, and destination repositories.
    After: return the motor base and candidate tip commit identifiers; evidence is not written here.
    """
    motor = root / "motor"
    motor.mkdir()
    _git(motor, "init", "-q")
    # La vista guarda el digest de los BYTES del canon y el checkout temporal debe
    # reproducirlos en cualquier plataforma.
    _git(motor, "config", "core.autocrlf", "false")
    _git(motor, "config", "user.email", "t@e.com")
    _git(motor, "config", "user.name", "T")
    initial = "# vuelo"
    if base_secret is not None:
        initial += f"\n{base_secret}"
    base = _commit(motor, "README.md", initial, "init")
    (motor / "docs").mkdir(parents=True, exist_ok=True)
    _commit(motor, "docs/fuente.md", source_content, "docs fuente")
    canon_text = (
        "| Pilar | Frase | Estado | messageId | Fuente | Mecanismo | A quien preguntar | Ambito |\n"
        "|---|---|---|---|---|---|---|---|\n"
        "| P33 | familias | RATIFICADA | c38d20f3-796a-4f56-ae3d-50c09952ce25 | docs/fuente.md | script.py | CO | G |\n"
    )
    base = _commit(
        motor,
        ".agent/rules/common/vuelo_pilares.md",
        canon_text,
        "canon P33",
    )
    if views:
        views_dir = motor / "prompts" / "vuelo_pilares_views"
        from scripts.flight.check_pilares_views_fresh import generate_views_and_indices

        generate_views_and_indices(
            motor / ".agent" / "rules" / "common" / "vuelo_pilares.md",
            views_dir,
            project_root=motor,
        )
        if stale_views:
            (views_dir / "vista_CO.md").write_text(
                "corrupted content", encoding="utf-8"
            )
        for p in sorted(views_dir.glob("*.md")):
            _git(motor, "add", str(p))
        base = _commit(
            motor,
            "prompts/vuelo_pilares_views/vista_CO.md",
            (views_dir / "vista_CO.md").read_text(encoding="utf-8"),
            "vistas pilares",
        )
    # WOT-2026-428a: un registro de productores AUSENTE es indistinguible de uno
    # ilegible para `_load_producer_registry` (ambos dan status="partial"); sin
    # este commit, el gate nuevo de focales derivados bloquearia con NO
    # VERIFICABLE cada test existente de este fichero.
    base = _commit(
        motor,
        ".agent/config/producer_registry.yaml",
        "productores: []\n",
        "registro de productores vacio",
    )
    if extra_base_files:
        for rel, content in extra_base_files.items():
            base = _commit(motor, rel, content, f"fixture base: {rel}")
    cand = root / "cand"
    _git(motor, "worktree", "add", "-q", "-b", "candidate", str(cand))
    _commit(cand, "src/a.py", "x = 1", f"{TICKET}: paso 1")
    tip = _commit(cand, "src/b.py", "x = 2", f"{TICKET}: paso 2")
    if ticket_payload is not None:
        tip = _commit(cand, "src/secret.txt", ticket_payload, f"{TICKET}: payload")
    destino = root / "destino"
    (destino / ".agent" / "collaboration").mkdir(parents=True)
    (destino / ".agent" / "collaboration" / "work_plan.md").write_text(
        f"# Work Plan\n\n## Metadata\n- **ID:** {TICKET}\n"
        "- **delivery_authority:** repo_motor\n",
        encoding="utf-8",
    )
    (destino / ".agent" / "collaboration" / "backlog.md").write_text(
        f"| Media | {TICKET} | fixture |\n", encoding="utf-8"
    )
    (destino / ".agent" / "collaboration" / f"FICHA_{TICKET}.md").write_text(
        "autor_modelo: codex|gpt-5.6-luna\nrevisor_modelo: claude|sonnet\n",
        encoding="utf-8",
    )
    _git(destino, "init", "-q")
    _git(destino, "config", "user.email", "t@e.com")
    _git(destino, "config", "user.name", "T")
    _git(destino, "add", "-A")
    _git(destino, "commit", "-q", "-m", "destino base")
    _git(destino, "update-ref", "refs/remotes/origin/main", "HEAD")
    return base, tip


class _WorldTemplate(NamedTuple):
    """Before: a built world has a stable root and commit identifiers.
    During: store the root, content manifest, and base and tip commits.
    After: expose immutable metadata for copying a world fixture.
    """

    root: Path
    manifest: dict[str, str]
    base: str
    tip: str


_WORLD_TEMPLATES: dict[tuple[Any, ...], _WorldTemplate] = {}


def _world_manifest(root: Path) -> dict[str, str]:
    """Before: root contains a completed world fixture.
    During: hash the content of every file below root using relative POSIX paths.
    After: return the complete content manifest.
    """
    manifest = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            manifest[path.relative_to(root).as_posix()] = digest
    return manifest


def _world_template(
    *,
    views: bool,
    stale_views: bool,
    ticket_payload: str | None,
    base_secret: str | None,
    source_content: str,
    extra_base_files: dict[str, str] | None,
) -> _WorldTemplate:
    """Before: the requested world key may be absent from the process cache.
    During: reuse a cached template or build and manifest one under the session root.
    After: return the template, or let a build failure escape without caching it.
    """
    from tests.conftest import SESSION_RUNTIME_ROOT

    key = (
        views,
        stale_views,
        ticket_payload,
        base_secret,
        source_content,
        tuple((extra_base_files or {}).items()),
    )
    template = _WORLD_TEMPLATES.get(key)
    if template is not None:
        return template
    factory = SESSION_RUNTIME_ROOT / "factory"
    factory.mkdir(parents=True, exist_ok=True)
    # dir keeps the template under the session root instead of tempfile.tempdir.
    root = Path(tempfile.mkdtemp(prefix="w601a-", dir=factory))
    base, tip = _build_world(
        root,
        views=views,
        stale_views=stale_views,
        ticket_payload=ticket_payload,
        base_secret=base_secret,
        source_content=source_content,
        extra_base_files=extra_base_files,
    )
    template = _WorldTemplate(root, _world_manifest(root), base, tip)
    _WORLD_TEMPLATES[key] = template
    return template


def _assert_world_template_unchanged(template: _WorldTemplate) -> None:
    """Before: template contains the manifest captured after construction.
    During: compare the saved manifest with the current template tree.
    After: raise an assertion listing every missing, extra, or changed path.
    """
    current = _world_manifest(template.root)
    missing = sorted(set(template.manifest) - set(current))
    extra = sorted(set(current) - set(template.manifest))
    changed = sorted(
        path
        for path in set(template.manifest) & set(current)
        if template.manifest[path] != current[path]
    )
    if missing or extra or changed:
        details = []
        if missing:
            details.append(f"missing={missing}")
        if extra:
            details.append(f"extra={extra}")
        if changed:
            details.append(f"changed={changed}")
        raise AssertionError("world template drift: " + "; ".join(details))


def _copy_world(template: _WorldTemplate, tmp_path: Path) -> World:
    """Before: template is an unchanged world fixture and tmp_path is empty.
    During: copy all repositories and repair the candidate worktree pointers.
    After: return independent motor, candidate, and destination repositories.
    """
    for name in ("motor", "cand", "destino"):
        shutil.copytree(template.root / name, tmp_path / name)
    motor = tmp_path / "motor"
    cand = tmp_path / "cand"
    # Writing over cand/.git gives PermissionError on Windows, so remove it first.
    (cand / ".git").unlink()
    admin = motor / ".git" / "worktrees" / "cand"
    (cand / ".git").write_text(
        f"gitdir: {admin.resolve().as_posix()}\n",
        encoding="utf-8",
        newline="\n",
    )
    (admin / "gitdir").write_text(
        f"{(cand / '.git').resolve().as_posix()}\n",
        encoding="utf-8",
        newline="\n",
    )
    return World(motor, cand, tmp_path / "destino", template.base, template.tip)


def _world(
    tmp_path: Path,
    *,
    evidence: bool = True,
    views: bool = True,
    stale_views: bool = False,
    ticket_payload: str | None = None,
    base_secret: str | None = None,
    source_content: str = "# fuente\n",
    extra_base_files: dict[str, str] | None = None,
) -> World:
    """Motor (rama del vuelo) + worktree candidato con 2 commits del ticket + destino.

    Before: callers request a toy integration world with fixture options.
    During: obtain an unchanged cached template, copy it, and optionally add evidence.
    After: return an independent world with the historical base and tip commits.
    """
    template = _world_template(
        views=views,
        stale_views=stale_views,
        ticket_payload=ticket_payload,
        base_secret=base_secret,
        source_content=source_content,
        extra_base_files=extra_base_files,
    )
    _assert_world_template_unchanged(template)
    w = _copy_world(template, tmp_path)
    if evidence:
        _write_family_evidence(
            w.destino,
            w.tip,
            [("nan_api", "deepseek-v4-flash"), ("kilo", "nan/glm5.3-flash")],
        )
    return World(w.motor, w.cand, tmp_path / "destino", template.base, template.tip)


def _write_default_gitleaks_config(motor: Path) -> None:
    (motor / ".gitleaks.toml").write_text(
        "[extend]\nuseDefault = true\n", encoding="utf-8"
    )


@pytest.fixture
def _real_gitleaks():
    """Exige el binario real Gitleaks 8.30.1; nunca salta silenciosamente."""
    result = subprocess.run(
        ["gitleaks", "version"], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, (
        "este test depende del binario real Gitleaks 8.30.1; "
        f"no se pudo ejecutar (rc={result.returncode}): {result.stderr}"
    )
    assert result.stdout.strip().removeprefix("v") == "8.30.1", (
        "este test depende exactamente de Gitleaks 8.30.1; "
        f"se obtuvo {result.stdout.strip()!r}"
    )


def _run(w: World, *extra: str, cwd: Path | None = None):
    return subprocess.run(
        [
            sys.executable,
            str(WRAPPER),
            "--ticket",
            TICKET,
            "--candidate",
            "candidate",
            "--project-root",
            str(w.destino),
            *extra,
        ],
        cwd=cwd or w.motor,
        capture_output=True,
        text=True,
    )


def _non_ff_world(
    tmp_path: Path,
    *,
    evidence: bool = True,
    candidate_change: tuple[str, str, str] | None = None,
    flight_change: tuple[str, str, str] | None = None,
    ticket_payload: str | None = None,
    source_content: str = "# fuente\n",
    extra_base_files: dict[str, str] | None = None,
) -> World:
    """Construye ramas divergentes para ejercitar el modo cherry-pick real."""
    w = _world(
        tmp_path,
        evidence=evidence,
        ticket_payload=ticket_payload,
        source_content=source_content,
        extra_base_files=extra_base_files,
    )
    if candidate_change is not None:
        rel, content, message = candidate_change
        w.tip = _commit(w.cand, rel, content, message)
    if evidence:
        _write_family_evidence(
            w.destino,
            w.tip,
            [("nan_api", "deepseek-v4-flash"), ("kilo", "nan/glm5.3-flash")],
        )
    if flight_change is not None:
        rel, content, message = flight_change
        _commit(w.motor, rel, content, message)
    return w


def _write_family_evidence(
    destino: Path,
    sha: str,
    lenses: list[tuple[str, str]],
    *,
    loop_id: str | None = None,
    nonce: str = "N-FAMILY",
    append: bool = False,
) -> None:
    ensemble = destino / ".agent" / "runtime" / "ensemble"
    ensemble.mkdir(parents=True, exist_ok=True)
    family_keys = tuple(
        dict.fromkeys((*EVIDENCE_BACKEND_KEYS, "BA08", "BA09", "BA150", "BA151"))
    )
    rows = []
    for index, (backend, model) in enumerate(lenses):
        row = {
            "event": "ronda",
            "commit_sha": sha,
            "backend_key": family_keys[index]
            if index < len(family_keys)
            else f"BA{index:02d}",
            "backend": backend,
            "model": model,
            "challenge_nonce": nonce,
            "ts": _TS_ROUND,
            "output_chars": 100,
            "evidencia": "veredicto",
        }
        if loop_id is not None:
            row["loop_id"] = loop_id
        rows.append(row)
    emission = {
        "ts": _TS_EMIT,
        "issued_before_ts": _TS_EMIT,
        "commit_sha": sha,
        "loop_id": loop_id if loop_id is not None else "L-FAMILY",
        "challenge_nonce": nonce,
        "issuer_backend_key": "BA01",
    }
    mode = "a" if append else "w"
    with (ensemble / "scorecard.jsonl").open(mode, encoding="utf-8") as handle:
        handle.write("".join(json.dumps(row) + "\n" for row in rows))
    with (ensemble / "emitted_nonces.jsonl").open(mode, encoding="utf-8") as handle:
        handle.write(json.dumps(emission) + "\n")


def _family_world(tmp_path: Path, lenses: list[tuple[str, str]]) -> World:
    w = _world(tmp_path, evidence=False)
    (w.destino / ".agent" / "collaboration" / f"FICHA_{TICKET}.md").write_text(
        "autor_modelo: codex|gpt-5.6-luna\nrevisor_modelo: claude|sonnet\n",
        encoding="utf-8",
    )
    _write_family_evidence(w.destino, w.tip, lenses)
    return w


_601A_DEFAULT = {
    "views": True,
    "stale_views": False,
    "ticket_payload": None,
    "base_secret": None,
    "source_content": "# fuente\n",
    "extra_base_files": None,
}


def _601a_copy(tmp_path: Path, **changes: Any) -> World:
    """Before: tmp_path is available for an isolated world copy.
    During: merge requested fixture changes into the six default template options.
    After: return a copied world without inherited evidence files.
    """
    options = {**_601A_DEFAULT, **changes}
    return _world(tmp_path, evidence=False, **options)


def _601a_seeded_template(monkeypatch, tmp_path: Path) -> _WorldTemplate:
    """Before: the shared process cache can contain the default template.
    During: obtain that template and seed a private cache with its matching entry.
    After: return the template selected by the private cache.
    """
    template = _world_template(**_601A_DEFAULT)
    private = {k: t for k, t in _WORLD_TEMPLATES.items() if t is template}
    monkeypatch.setattr(
        sys.modules[__name__],
        "_WORLD_TEMPLATES",
        private,
    )
    return template


def test_601a_w04_copy_is_its_own_repository(tmp_path: Path) -> None:
    """Before: the default world template may already be in the process cache.
    During: copy the default world and inspect its Git worktree pointers.
    After: the copy names only its own repositories and common Git directory.
    """
    template = _world_template(**_601A_DEFAULT)
    w = _601a_copy(tmp_path)
    listed = _git(w.motor, "worktree", "list", "--porcelain")
    worktree_paths = {
        Path(line.removeprefix("worktree ")).resolve()
        for line in listed.splitlines()
        if line.startswith("worktree ")
    }
    expected_paths = {w.motor.resolve(), w.cand.resolve()}
    assert worktree_paths == expected_paths, "w-04 arboles: " + repr(
        sorted(path.as_posix() for path in worktree_paths)
    )
    forbidden = []
    for root in (w.motor / ".git", w.destino / ".git", w.cand / ".git"):
        paths = [root] if root.is_file() else root.rglob("*")
        for path in paths:
            if path.is_file():
                raw = path.read_bytes().lower()
                needles = (
                    str(template.root).encode().lower(),
                    str(template.root).replace("/", "\\").encode().lower(),
                    str(template.root).replace("\\", "/").encode().lower(),
                    str(template.root).replace("\\", "\\\\").encode().lower(),
                )
                if any(value in raw for value in needles):
                    forbidden.append(path.relative_to(tmp_path).as_posix())
    assert forbidden == [], "w-04 rutas: " + repr(forbidden)
    common = _git(w.cand, "rev-parse", "--git-common-dir")
    assert Path(common).resolve() == (w.motor / ".git").resolve(), (
        "w-04 comun: common dir inesperado: " + common
    )


def test_601a_w05_using_a_copy_leaves_template_and_others_as_built(
    tmp_path: Path, monkeypatch
) -> None:
    """Before: the private world template cache is empty.
    During: mutate one copy, then request another copy of the same key.
    After: the template and both copies retain their independent expected state.
    """
    monkeypatch.setattr(sys.modules[__name__], "_WORLD_TEMPLATES", {})
    used = _601a_copy(tmp_path / "used")
    older = _601a_copy(tmp_path / "older")
    template = next(iter(_WORLD_TEMPLATES.values()))
    built_manifest = dict(template.manifest)
    assert used.motor.parent != template.root, "w-05 plantilla: " + str(used.motor)
    flight_base = _commit(used.motor, "README.md", "# cambiado\n", "cambia motor")
    current_template = _world_manifest(template.root)
    template_drift = sorted(set(built_manifest) ^ set(current_template)) + sorted(
        path
        for path in set(built_manifest) & set(current_template)
        if built_manifest[path] != current_template[path]
    )
    assert template_drift == [], "w-05 plantilla: " + repr(template_drift)
    _git(used.cand, "rebase", flight_base)
    _commit(used.cand, "src/a.py", "x = 2", "cambia cand")
    _commit(used.destino, "resultado.txt", "ok\n", "cambia destino")
    _201e_local_identity(used.motor, "user.email", "a@b")
    _git(used.cand, "checkout", "--detach", "-q")
    _git(used.motor, "branch", "-D", "candidate")
    current_template = _world_manifest(template.root)
    template_drift = sorted(set(built_manifest) ^ set(current_template)) + sorted(
        path
        for path in set(built_manifest) & set(current_template)
        if built_manifest[path] != current_template[path]
    )
    assert template_drift == [], "w-05 plantilla: " + repr(template_drift)
    newer = _601a_copy(tmp_path / "newer")
    expected_drift = {"cand/.git", "motor/.git/worktrees/cand/gitdir"}
    for copy in (older, newer):
        current = _world_manifest(copy.motor.parent)
        missing = set(built_manifest) - set(current)
        extra = set(current) - set(built_manifest)
        changed = {
            path
            for path in set(built_manifest) & set(current)
            if built_manifest[path] != current[path]
        }
        drift = missing | extra | changed
        assert drift == expected_drift, "w-05 copia: " + repr(drift)
        heads = (
            _git(copy.motor, "rev-parse", "HEAD"),
            _git(copy.cand, "rev-parse", "HEAD"),
        )
        assert heads == (template.base, template.tip), "w-05 cabezas: " + repr(heads)
        branch = _git(copy.cand, "branch", "--show-current")
        assert branch == "candidate", "w-05 rama: " + repr(branch)
        identity = _git(copy.motor, "config", "user.email")
        assert identity == "t@e.com", "w-05 identidad: " + repr(identity)
        content = (
            (copy.motor / "README.md").read_text(),
            (copy.cand / "src/a.py").read_text(),
        )
        assert content == ("# vuelo", "x = 1"), "w-05 contenido: " + repr(content)


@pytest.mark.parametrize(
    "kind", ["contenido", "borrado", "anadido"], ids=["contenido", "borrado", "anadido"]
)
def test_601a_w06_changed_template_is_noticed(
    kind: str, tmp_path: Path, monkeypatch
) -> None:
    """Before: the cache contains a manifest for a cloned default template.
    During: change, remove, or add one template file without running Git.
    After: requesting the template raises an assertion naming the drifted path.
    """
    template = _601a_seeded_template(monkeypatch, tmp_path)
    clone = tmp_path / "template"
    shutil.copytree(template.root, clone)
    template = template._replace(root=clone, manifest=_world_manifest(clone))
    monkeypatch.setattr(
        sys.modules[__name__],
        "_WORLD_TEMPLATES",
        {key: template for key in _WORLD_TEMPLATES},
    )
    baseline = _601a_copy(tmp_path / "baseline")
    assert baseline.motor.is_dir(), "w-06 inicial: " + str(baseline.motor)
    path = template.root / "motor" / "docs" / "fuente.md"
    if kind == "contenido":
        before = path.stat()
        path.write_text("# cambio\n", encoding="utf-8")
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        after = path.stat()
        assert (after.st_size, after.st_mtime_ns) == (
            before.st_size,
            before.st_mtime_ns,
        ), "w-06 aviso: tamano/fecha: " + repr((after.st_size, after.st_mtime_ns))
    elif kind == "borrado":
        path.unlink()
    else:
        new_path = template.root / "motor" / "docs" / "nuevo.md"
        new_path.write_text("nuevo\n", encoding="utf-8")
    expected_path = (
        "motor/docs/nuevo.md" if kind == "anadido" else "motor/docs/fuente.md"
    )
    error = ""
    try:
        _601a_copy(tmp_path / "copy")
    except AssertionError as exc:
        error = str(exc)
    assert expected_path in error, "w-06 aviso: " + error


def _601a_read_content(field: str, world: World) -> Any:
    """Before: world is a copy made for one cache-key parameter.
    During: read the literal content represented by that parameter from disk.
    After: return text, None, a boolean, or ordered fixture commit names.
    """
    if field == "views":
        path = world.motor / "prompts" / "vuelo_pilares_views" / "vista_CO.md"
        return path.exists()
    if field == "stale_views":
        path = world.motor / "prompts" / "vuelo_pilares_views" / "vista_CO.md"
        return path.exists() and path.read_text().startswith("corrupted")
    if field == "ticket_payload":
        path = world.cand / "src" / "secret.txt"
        return path.read_text() if path.exists() else None
    if field == "base_secret":
        return (world.motor / "README.md").read_text()
    if field == "source_content":
        return (world.motor / "docs" / "fuente.md").read_text()
    messages = _git(world.motor, "log", "--format=%s", "--reverse").splitlines()
    found = [
        m.removeprefix("fixture base: ")
        for m in messages
        if m.startswith("fixture base: ")
    ]
    return found


@pytest.mark.parametrize(
    "field, variant, expected_calls, expected_values",
    [
        ("views", False, 1, (True, False, True, False)),
        ("stale_views", True, 1, (False, True, False, True)),
        ("ticket_payload", "w07\n", 1, (None, "w07\n", None, "w07\n")),
        (
            "base_secret",
            "w07",
            1,
            ("# vuelo", "# vuelo\nw07", "# vuelo", "# vuelo\nw07"),
        ),
        ("source_content", "w07\n", 1, ("# fuente\n", "w07\n", "# fuente\n", "w07\n")),
        ("extra_base_files", {"a": "1"}, 1, ([], ["a"], [], ["a"])),
        (
            "orden",
            {"b": "2", "a": "1"},
            2,
            (["a", "b"], ["b", "a"], ["a", "b"], ["b", "a"]),
        ),
    ],
    ids=[
        "views",
        "stale_views",
        "ticket_payload",
        "base_secret",
        "source_content",
        "extra_base_files",
        "orden",
    ],
)
def test_601a_w07_each_key_has_its_template(
    field: str,
    variant: Any,
    expected_calls: int,
    expected_values: tuple[Any, Any, Any, Any],
    tmp_path: Path,
    monkeypatch,
) -> None:
    """Before: the shared default template is available to seed a private cache.
    During: request equal and variant configurations for one cache-key field.
    After: the expected number of builds and literal copied contents are observed.
    """
    _601a_seeded_template(monkeypatch, tmp_path)
    calls = 0
    original = _build_world

    def counted(*args, **kwargs):
        nonlocal calls
        calls += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(sys.modules[__name__], "_build_world", counted)
    first = dict(_601A_DEFAULT)
    if field == "orden":
        first["extra_base_files"] = {"a": "1", "b": "2"}
    variant_options = dict(_601A_DEFAULT)
    variant_options["extra_base_files" if field == "orden" else field] = variant
    worlds = [
        _601a_copy(tmp_path / "default1", **first),
        _601a_copy(tmp_path / "variant1", **variant_options),
        _601a_copy(tmp_path / "default2", **first),
        _601a_copy(tmp_path / "variant2", **variant_options),
    ]
    assert calls == expected_calls, "w-07 construcciones: " + str(calls)
    seen = tuple(_601a_read_content(field, world) for world in worlds)
    assert seen == expected_values, "w-07 contenido: " + repr(seen)


def test_601a_w08_evidence_is_not_inherited(tmp_path: Path, monkeypatch) -> None:
    """Before: the requested world key has no cached template.
    During: request one copy with evidence and another without evidence.
    After: evidence exists only in the first copied destination.
    """
    monkeypatch.setattr(sys.modules[__name__], "_WORLD_TEMPLATES", {})
    with_evidence = _world(tmp_path / "with", evidence=True)
    without_evidence = _world(tmp_path / "without", evidence=False)
    ensemble = with_evidence.destino / ".agent" / "runtime" / "ensemble"
    assert sorted(p.name for p in ensemble.iterdir()) == [
        "emitted_nonces.jsonl",
        "scorecard.jsonl",
    ], "w-08 con: " + repr(sorted(p.name for p in ensemble.iterdir()))
    absent = (
        list((without_evidence.destino / ".agent" / "runtime" / "ensemble").glob("*"))
        if (without_evidence.destino / ".agent" / "runtime" / "ensemble").exists()
        else []
    )
    assert absent == [], "w-08 sin: " + repr(absent)


def test_601a_w09_failed_build_is_red_and_retried(tmp_path: Path, monkeypatch) -> None:
    """Before: the world cache is empty and construction can fail once.
    During: fail the first build after creating part of its root, then retry it.
    After: the first error is visible and the second request returns a complete world.
    """
    monkeypatch.setattr(sys.modules[__name__], "_WORLD_TEMPLATES", {})
    original = _build_world
    calls = 0

    def failing_once(root, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            (root / "motor").mkdir(parents=True)
            raise RuntimeError("w09 a medias")
        return original(root, **kwargs)

    monkeypatch.setattr(sys.modules[__name__], "_build_world", failing_once)
    try:
        _world(tmp_path / "first", evidence=False)
    except (Exception, pytest.skip.Exception) as exc:
        assert str(exc) == "w09 a medias", "w-09 rojo: error inesperado: " + str(exc)
    else:
        raise AssertionError("w-09 rojo: la primera construccion no fallo")
    try:
        second = _world(tmp_path / "second", evidence=False)
        second_error = ""
    except Exception as exc:
        second = None
        second_error = repr(exc)
    assert calls == 2, "w-09 llamadas: " + str(calls)
    assert isinstance(second, World), "w-09 segunda: " + (second_error or repr(second))
    template = next(iter(_WORLD_TEMPLATES.values()))
    heads = (
        _git(second.motor, "rev-parse", "HEAD"),
        _git(second.cand, "rev-parse", "HEAD"),
    )
    assert heads == (template.base, template.tip), "w-09 cabezas: " + repr(heads)
    subject = _git(second.destino, "log", "-1", "--format=%s")
    assert subject == "destino base", "w-09 destino: " + repr(subject)


def test_601a_w10_template_lives_in_the_session_root() -> None:
    """Before: the default world template may already be in the process cache.
    During: build the default template through the session-aware factory.
    After: the template parent is SESSION_RUNTIME_ROOT/factory.
    """
    from tests.conftest import SESSION_RUNTIME_ROOT

    template = _world_template(**_601A_DEFAULT)
    assert template.root.parent == SESSION_RUNTIME_ROOT / "factory", (
        "w-10 raiz: " + str(template.root)
    )


def _eq_world(tmp_path: Path) -> tuple[World, str]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    world = _world(tmp_path, evidence=False)
    base = _commit(world.motor, "README.md", "# base\n", "WOT-2026-901a: base")
    _git(world.cand, "checkout", "-q", "-B", "s", base)
    source = _commit(world.cand, "src/x.py", "x = 1\n", f"{TICKET}: cambio")
    branch_base = _commit(world.motor, "docs/otro.md", "otro\n", "WOT-2026-902b: otro")
    _git(world.cand, "checkout", "-q", "-B", "candidate", branch_base)
    subprocess.run(
        ["git", "-C", str(world.cand), "cherry-pick", source],
        capture_output=True,
        check=True,
    )
    tip = _git(world.cand, "rev-parse", "HEAD")
    return World(world.motor, world.cand, world.destino, branch_base, tip), source


BUENAS = [
    ("nan_api", "deepseek-v4-flash"),
    ("kilo", "nan/glm5.3-flash"),
]
MALAS = [
    ("nan_api", "deepseek-v4-flash"),
    ("codex", "gpt-5.6-luna"),
]
LOOP = "L-FAMILY"


def _archived_world_157f(
    tmp_path: Path,
    *,
    anterior: bool = True,
    publicado: bool = False,
    ref: bool = True,
    riesgo: bool = False,
    filas: int = 1,
    viva: bool = False,
) -> World:
    """Build a real integration world with an optional archived ticket row.

    Before: ``tmp_path`` is empty and the shared world fixture is available.
    During: creates the prior delivery, remote reference, evidence and rows.
    After: returns a world whose candidate and base match the requested state.
    """
    w = _world(tmp_path, evidence=False)
    base_before_previous = w.base
    previous = None
    if anterior:
        previous = _commit(
            w.motor,
            "docs/previo.md",
            "entrega anterior\n",
            f"{TICKET}: entrega anterior",
        )
        _git(w.cand, "rebase", previous)
        w.base = previous
        w.tip = _git(w.cand, "rev-parse", "HEAD")
    if ref:
        if anterior:
            reference = previous if publicado else base_before_previous
        else:
            reference = w.base
        _git(w.motor, "update-ref", "refs/remotes/origin/main", reference)
    _write_family_evidence(w.destino, w.tip, BUENAS)

    backlog = w.destino / ".agent" / "collaboration" / "backlog.md"
    if viva:
        backlog.write_text(f"| Media | {TICKET} | fixture |\n", encoding="utf-8")
    else:
        backlog.write_text("", encoding="utf-8")
    if filas:
        archive = (
            w.destino / ".agent" / "collaboration" / "_archive" / "backlog_done.md"
        )
        archive.parent.mkdir(parents=True, exist_ok=True)
        risk = "[RIESGO: alto] " if riesgo else ""
        archive.write_text(
            "".join(f"| Media | {TICKET} | {risk}fixture |\n" for _ in range(filas)),
            encoding="utf-8",
        )
    return w


def test_157f_a01_archived_row_integrates_as_completo(tmp_path: Path) -> None:
    """Before: one valid archived row has an unpublished delivery. During: integrate it. After: complete review is recorded."""
    w = _archived_world_157f(tmp_path)

    rc, _lines = it.integrate(TICKET, "candidate", w.destino, w.motor)

    assert rc == 0
    assert _git(w.motor, "rev-parse", "HEAD") == w.tip
    receipt = json.loads(it.receipt_path(w.destino, w.tip).read_text(encoding="utf-8"))
    assert receipt["mode"] == "integrate"
    assert receipt["level"] == "completo"
    assert "fila-archivada" in receipt["reasons"]


def test_157f_a02_archived_high_risk_token_is_recorded(tmp_path: Path) -> None:
    """Before: the archived row carries the high-risk token. During: integrate it. After: both risk reasons are recorded."""
    w = _archived_world_157f(tmp_path, riesgo=True)

    rc, _lines = it.integrate(TICKET, "candidate", w.destino, w.motor)

    assert rc == 0
    assert _git(w.motor, "rev-parse", "HEAD") == w.tip
    receipt = json.loads(it.receipt_path(w.destino, w.tip).read_text(encoding="utf-8"))
    assert receipt["level"] == "completo"
    assert "ficha-riesgo-alto" in receipt["reasons"]
    assert "fila-archivada" in receipt["reasons"]


def test_157f_a03_published_ticket_is_rejected(tmp_path: Path) -> None:
    """Before: origin/main already contains the prior delivery. During: classify the archived row. After: publication is rejected."""
    w = _archived_world_157f(tmp_path, publicado=True)

    rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)

    assert rc == 2
    assert lines[0] == (
        "NO VERIFICABLE review_level ticket-archivado-sin-commits-por-publicar"
    )
    assert _git(w.motor, "rev-parse", "HEAD") == w.base
    assert not it.receipt_path(w.destino, w.tip).exists()


def test_157f_a04_first_commit_of_archived_ticket_is_rejected(tmp_path: Path) -> None:
    """Before: an archived row has no prior ticket delivery. During: integrate it. After: the missing publication window blocks it."""
    w = _archived_world_157f(tmp_path, anterior=False)

    rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)

    assert rc == 2
    assert lines[0] == (
        "NO VERIFICABLE review_level ticket-archivado-sin-commits-por-publicar"
    )
    assert _git(w.motor, "rev-parse", "HEAD") == w.base
    assert not it.receipt_path(w.destino, w.tip).exists()


@pytest.mark.parametrize(
    "viva, filas", [(True, 0), (False, 1)], ids=["viva", "archivada"]
)
def test_157f_a05_unresolved_origin_main(
    tmp_path: Path, viva: bool, filas: int
) -> None:
    """Before: origin/main is unresolved. During: integrate a live or archived row. After: only the archived row fails on that reference."""
    w = _archived_world_157f(tmp_path, ref=False, viva=viva, filas=filas)

    rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)

    if viva:
        assert rc == 0
        assert _git(w.motor, "rev-parse", "HEAD") == w.tip
        receipt = json.loads(
            it.receipt_path(w.destino, w.tip).read_text(encoding="utf-8")
        )
        assert receipt["mode"] == "integrate"
    else:
        assert rc == 2
        assert lines[0] == (
            "NO VERIFICABLE review_level ticket-archivado-sin-commits-por-publicar"
        )
        assert _git(w.motor, "rev-parse", "HEAD") == w.base
        assert not it.receipt_path(w.destino, w.tip).exists()


def test_157f_a06_row_in_backlog_and_archive_is_rejected(tmp_path: Path) -> None:
    """Before: the ticket is live and archived. During: integrate it. After: the cross-source duplicate blocks it."""
    w = _archived_world_157f(tmp_path, viva=True)

    rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)

    assert rc == 2
    assert lines[0] == "NO VERIFICABLE review_level ticket-en-backlog-y-archivo"
    assert _git(w.motor, "rev-parse", "HEAD") == w.base
    assert not it.receipt_path(w.destino, w.tip).exists()


def test_157f_a07_row_nowhere_keeps_the_current_message(tmp_path: Path) -> None:
    """Before: the ticket is in neither source. During: integrate it. After: the current fail-closed message remains."""
    w = _archived_world_157f(tmp_path, filas=0)

    rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)

    assert rc == 2
    assert lines[0] == "NO VERIFICABLE review_level ticket-ausente-o-duplicado"
    assert _git(w.motor, "rev-parse", "HEAD") == w.base
    assert not it.receipt_path(w.destino, w.tip).exists()


def test_157f_a08_two_archived_rows_keep_the_current_message(tmp_path: Path) -> None:
    """Before: the archive repeats the ticket. During: integrate it. After: the current duplicate message remains."""
    w = _archived_world_157f(tmp_path, filas=2)

    rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)

    assert rc == 2
    assert lines[0] == "NO VERIFICABLE review_level ticket-ausente-o-duplicado"
    assert _git(w.motor, "rev-parse", "HEAD") == w.base
    assert not it.receipt_path(w.destino, w.tip).exists()


def test_157f_a09_missing_archive_file_with_live_row_integrates(tmp_path: Path) -> None:
    """Before: the live row has no archive file. During: integrate it. After: live behavior is unchanged."""
    w = _world(tmp_path)
    archive = w.destino / ".agent" / "collaboration" / "_archive" / "backlog_done.md"
    assert not archive.exists()

    rc, _lines = it.integrate(TICKET, "candidate", w.destino, w.motor)

    assert rc == 0
    assert _git(w.motor, "rev-parse", "HEAD") == w.tip
    receipt = json.loads(it.receipt_path(w.destino, w.tip).read_text(encoding="utf-8"))
    assert receipt["mode"] == "integrate"


def test_157f_a11_archived_row_cannot_be_lowered(tmp_path: Path) -> None:
    """Before: an archived row requests a motivated downgrade. During: integrate it. After: complete remains fixed."""
    w = _archived_world_157f(tmp_path)

    rc, _lines = it.integrate(
        TICKET,
        "candidate",
        w.destino,
        w.motor,
        prev_level="completo",
        lower_reason="motivo",
    )

    assert rc == 0
    assert _git(w.motor, "rev-parse", "HEAD") == w.tip
    receipt = json.loads(it.receipt_path(w.destino, w.tip).read_text(encoding="utf-8"))
    assert receipt["level"] == "completo"
    assert "fila-archivada" in receipt["reasons"]
    assert not any(
        reason.startswith("bajada-con-motivo") for reason in receipt["reasons"]
    )


@pytest.mark.parametrize(
    "control", ["familia", "lentes", "gitleaks"], ids=["familia", "lentes", "gitleaks"]
)
def test_157f_a12_other_gates_still_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, control: str
) -> None:
    """Before: one independent gate is red. During: integrate the archived world. After: that gate blocks before review output."""
    w = _archived_world_157f(tmp_path)
    if control == "familia":
        _write_family_evidence(w.destino, w.tip, MALAS)
    elif control == "lentes":
        (w.destino / ".agent" / "runtime" / "ensemble" / "scorecard.jsonl").unlink()
    else:
        monkeypatch.setattr(
            it,
            "ticket_window_gitleaks_gate",
            lambda *args, **kwargs: vua.Decision(False, "gitleaks-findings"),
        )

    rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)

    assert rc != 0
    assert _git(w.motor, "rev-parse", "HEAD") == w.base
    assert not it.receipt_path(w.destino, w.tip).exists()
    first = lines[0].lower()
    assert "review_level" not in first
    if control == "familia":
        assert "familia" in first
    elif control == "lentes":
        assert first.startswith("fail audit del bucle")
    else:
        assert first.startswith("fail hallazgo de gitleaks")


def test_157f_a13_live_row_small_change_stays_delta(tmp_path: Path) -> None:
    """Before: a live row has a small ordinary change. During: integrate it. After: the level remains delta."""
    w = _archived_world_157f(tmp_path, viva=True, filas=0)

    rc, _lines = it.integrate(TICKET, "candidate", w.destino, w.motor)

    assert rc == 0
    assert _git(w.motor, "rev-parse", "HEAD") == w.tip
    receipt = json.loads(it.receipt_path(w.destino, w.tip).read_text(encoding="utf-8"))
    assert receipt["mode"] == "integrate"
    assert receipt["level"] == "delta"
    assert "fila-archivada" not in receipt["reasons"]


def test_246e_e05_integrate_por_equivalencia(tmp_path):
    world, source = _eq_world(tmp_path)
    _write_family_evidence(world.destino, source, BUENAS, loop_id=LOOP, nonce="N-S")
    rc, lines = it.integrate(TICKET, "candidate", world.destino, world.motor)
    assert rc == 0
    assert lines[0].startswith("OK integrate")
    for key in EVIDENCE_BACKEND_KEYS:
        line = f"EQUIVALENCIA {world.tip} <- {source}: {key}"
        assert lines.count(line) == 1
    assert _git(world.motor, "rev-parse", "HEAD") == world.tip
    assert it.receipt_path(world.destino, world.tip).is_file()


def test_246e_e05_attest_por_equivalencia(tmp_path):
    world, source = _eq_world(tmp_path)
    _write_family_evidence(world.destino, source, BUENAS, loop_id=LOOP, nonce="N-S")
    subprocess.run(
        ["git", "-C", str(world.motor), "merge", "--ff-only", "candidate"],
        capture_output=True,
        check=True,
    )
    rc, lines = it.integrate(
        TICKET, "candidate", world.destino, world.motor, attest=True
    )
    assert rc == 0
    assert lines[0].startswith("OK attest")
    for key in EVIDENCE_BACKEND_KEYS:
        line = f"EQUIVALENCIA {world.tip} <- {source}: {key}"
        assert lines.count(line) == 1


def test_246e_e05_check_family_por_equivalencia(tmp_path, capsys):
    world, source = _eq_world(tmp_path)
    _write_family_evidence(world.destino, source, BUENAS, loop_id=LOOP, nonce="N-S")
    rc = it.main(
        [
            "--ticket",
            TICKET,
            "--candidate",
            "candidate",
            "--project-root",
            str(world.destino),
            "--motor-root",
            str(world.motor),
            "--check-family",
        ]
    )
    lines = capsys.readouterr().out.splitlines()
    assert rc == 0
    assert lines[0] == f"OK familia {TICKET} 2 lentes contadas"
    for key in EVIDENCE_BACKEND_KEYS:
        line = f"EQUIVALENCIA {world.tip} <- {source}: {key}"
        assert lines.count(line) == 1


def test_246e_e05_integrate_en_rojo_imprime_la_equivalencia(tmp_path):
    world, source = _eq_world(tmp_path)
    _write_family_evidence(world.destino, source, BUENAS[:1], loop_id=LOOP, nonce="N-S")
    rc, lines = it.integrate(TICKET, "candidate", world.destino, world.motor)
    assert rc == 1
    assert lines[0].startswith("FAIL audit")
    assert (
        lines.count(f"EQUIVALENCIA {world.tip} <- {source}: {EVIDENCE_BACKEND_KEYS[0]}")
        == 1
    )
    assert _git(world.motor, "rev-parse", "HEAD") == world.base
    assert not it.receipt_path(world.destino, world.tip).exists()


def test_246e_e04_familia_del_autor_en_s_se_rechaza(tmp_path):
    world, source = _eq_world(tmp_path)
    _write_family_evidence(world.destino, source, MALAS, loop_id=LOOP, nonce="N-S")
    family_rc, family_lines = it.check_family(
        TICKET, "candidate", world.destino, world.motor
    )
    assert family_rc == 1
    assert any("autor" in line for line in family_lines)
    assert any("EQUIVALENCIA" in line for line in family_lines)
    rc, _lines = it.integrate(TICKET, "candidate", world.destino, world.motor)
    assert rc == 1
    assert _git(world.motor, "rev-parse", "HEAD") == world.base


def test_246e_e06_dos_loops_no_cuentan(tmp_path):
    world, source = _eq_world(tmp_path)
    _write_family_evidence(
        world.destino, source, BUENAS, loop_id=LOOP, nonce="N-FAMILY"
    )
    _write_family_evidence(
        world.destino,
        source,
        BUENAS,
        loop_id="OTRO",
        nonce="N-OTRO",
        append=True,
    )
    family_rc, family_lines = it.check_family(
        TICKET, "candidate", world.destino, world.motor
    )
    assert family_rc == 2
    assert any("cero lentes contadas" in line for line in family_lines)
    assert not any("EQUIVALENCIA" in line for line in family_lines)
    rc, _lines = it.integrate(TICKET, "candidate", world.destino, world.motor)
    assert rc == 1


def test_246e_t_acreditado_solo_ignora_la_familia_de_s(tmp_path):
    world, source = _eq_world(tmp_path)
    _write_family_evidence(world.destino, world.tip, BUENAS, loop_id=LOOP, nonce="N-T")
    _write_family_evidence(
        world.destino, source, MALAS, loop_id=LOOP, nonce="N-S", append=True
    )
    rc, lines = it.integrate(TICKET, "candidate", world.destino, world.motor)
    assert rc == 0
    assert not any("EQUIVALENCIA" in line for line in lines)


def test_246e_check_family_suelto_suma_las_de_s(tmp_path):
    world, source = _eq_world(tmp_path)
    _write_family_evidence(world.destino, world.tip, BUENAS, loop_id=LOOP, nonce="N-T")
    _write_family_evidence(
        world.destino, source, MALAS, loop_id=LOOP, nonce="N-S", append=True
    )
    rc_with, _lines_with = it.check_family(
        TICKET, "candidate", world.destino, world.motor
    )
    rc_without, _lines_without = it.check_family(
        TICKET, "candidate", world.destino, world.motor, False
    )
    assert rc_with == 1
    assert rc_without == 0


@pytest.mark.parametrize("lenses", [BUENAS, MALAS], ids=["buenas", "malas"])
def test_246e_e06_check_family_igual_que_emitida_sobre_t(tmp_path, lenses):
    world, source = _eq_world(tmp_path)
    _write_family_evidence(world.destino, source, lenses, loop_id=LOOP, nonce="N-S")
    source_rc, source_lines = it.check_family(
        TICKET, "candidate", world.destino, world.motor
    )
    _write_family_evidence(world.destino, world.tip, lenses, loop_id=LOOP, nonce="N-T")
    target_rc, target_lines = it.check_family(
        TICKET, "candidate", world.destino, world.motor
    )

    def without_equivalence(lines):
        return [line for line in lines if "EQUIVALENCIA" not in line]

    assert source_rc == target_rc
    assert without_equivalence(source_lines) == without_equivalence(target_lines)


@pytest.mark.parametrize(
    "lenses", [BUENAS, BUENAS[:1], MALAS], ids=["buenas", "una", "malas"]
)
def test_246e_e06_integrate_igual_que_emitida_sobre_t(tmp_path, lenses):
    source_world, source = _eq_world(tmp_path / "s")
    _write_family_evidence(
        source_world.destino, source, lenses, loop_id=LOOP, nonce="N-S"
    )
    source_rc, source_lines = it.integrate(
        TICKET, "candidate", source_world.destino, source_world.motor
    )
    target_world, _target_source = _eq_world(tmp_path / "t")
    _write_family_evidence(
        target_world.destino, target_world.tip, lenses, loop_id=LOOP, nonce="N-T"
    )
    target_rc, target_lines = it.integrate(
        TICKET, "candidate", target_world.destino, target_world.motor
    )
    assert source_rc == target_rc
    assert source_lines[0].split()[:2] == target_lines[0].split()[:2]


def test_246e_e01_audit_line_usa_la_raiz_recibida(tmp_path):
    world, source = _eq_world(tmp_path)
    _write_family_evidence(world.destino, source, BUENAS, loop_id=LOOP, nonce="N-S")
    line = f"{world.tip} code phase=MANAGER_REVIEW delivery_authority=repo_motor"
    assert it._audit_line(world.destino, line, world.motor) == (world.tip, [])
    _tip, failures = it._audit_line(world.destino, line)
    assert len(failures) == 1


def test_246e_sin_equivalencia_no_la_nombra(tmp_path):
    world, _source = _eq_world(tmp_path)
    _write_family_evidence(world.destino, world.tip, BUENAS, loop_id=LOOP, nonce="N-T")
    rc, lines = it.integrate(TICKET, "candidate", world.destino, world.motor)
    assert rc == 0
    assert not any("EQUIVALENCIA" in line for line in lines)


def test_check_family_cli_accepts_distinct_families_and_rejects_author_mutant(
    tmp_path, capsys
):
    w = _family_world(
        tmp_path,
        [("nan_api", "deepseek-v4-flash"), ("kilo", "nan/glm5.3-flash")],
    )
    rc = it.main(
        [
            "--ticket",
            TICKET,
            "--candidate",
            "candidate",
            "--project-root",
            str(w.destino),
            "--motor-root",
            str(w.motor),
            "--check-family",
        ]
    )
    assert rc == 0
    assert capsys.readouterr().out.startswith(f"OK familia {TICKET}")

    _write_family_evidence(
        w.destino, w.tip, [("codex", "gpt-5.6-luna"), ("kilo", "nan/glm5.3-flash")]
    )
    rc = it.main(
        [
            "--ticket",
            TICKET,
            "--candidate",
            "candidate",
            "--project-root",
            str(w.destino),
            "--motor-root",
            str(w.motor),
            "--check-family",
        ]
    )
    assert rc == 1
    assert "autor" in capsys.readouterr().out


def test_d04_real_ticket_family_contract_and_author_mutant(tmp_path, capsys):
    w = _family_world(
        tmp_path,
        [("opencode", "nan/mimo-v2.6-flash"), ("nan_api", "deepseek-v4-flash")],
    )
    ficha = w.destino / ".agent" / "collaboration" / "FICHA_WOT-2026-221d.md"
    ficha.write_text(
        "autor_modelo: codex|gpt-5.6-luna\nrevisor_modelo: claude|sonnet-5\n",
        encoding="utf-8",
    )
    args = [
        "--ticket",
        "WOT-2026-221d",
        "--candidate",
        "candidate",
        "--project-root",
        str(w.destino),
        "--motor-root",
        str(w.motor),
        "--check-family",
    ]
    assert it.main(args) == 0
    assert capsys.readouterr().out.startswith("OK familia WOT-2026-221d")
    _write_family_evidence(
        w.destino,
        w.tip,
        [("opencode", "nan/mimo-v2.6-flash"), ("codex", "gpt-5.6-luna")],
    )
    assert it.main(args) == 1
    assert "autor" in capsys.readouterr().out


def test_family_contract_parser_and_canon_boundaries():
    with pytest.raises(it.FamilyCheckError):
        it.parse_ficha_models("autor_modelo: codex|gpt-5.6-luna\n")
    with pytest.raises(it.FamilyCheckError):
        it.parse_ficha_models("autor_modelo: codex\nrevisor_modelo: claude|sonnet\n")
    with pytest.raises(it.FamilyCheckError, match="repetida"):
        it.parse_ficha_models(
            "autor_modelo: codex|gpt-5.6-luna\n"
            "autor_modelo: claude|sonnet\n"
            "revisor_modelo: claude|sonnet\n"
        )
    with pytest.raises(it.FamilyCheckError, match="repetida"):
        it.parse_ficha_models(
            "autor_modelo: codex|gpt-5.6-luna\n"
            "revisor_modelo: claude|sonnet\n"
            "revisor_modelo: kilo|nan/gemma4\n"
        )
    with pytest.raises(it.FamilyCheckError, match="mal formada"):
        it.parse_ficha_models("autor_modelo: codex|\nrevisor_modelo: claude|sonnet\n")
    assert it.canon_p33_status("| P33 | regla | NO RATIFICADA |\n") == "NO RATIFICADA"
    assert it.canon_p33_status("| P32 | regla | RATIFICADA |\n") is None


def test_check_family_unresolvable_declaration_is_rc2(tmp_path):
    w = _family_world(
        tmp_path,
        [("kilo", "nan/glm5.3-flash"), ("kilo", "nan/gemma4")],
    )
    (w.destino / ".agent" / "collaboration" / f"FICHA_{TICKET}.md").write_text(
        "autor_modelo: nano|desconocido\nrevisor_modelo: claude|sonnet\n",
        encoding="utf-8",
    )
    rc, lines = it.check_family(TICKET, "candidate", w.destino, w.motor)
    assert rc == 2
    assert "sin familia para backend/modelo" in lines[0]


def test_check_family_reviewer_and_canon_mutants_are_not_green(tmp_path):
    w = _family_world(
        tmp_path,
        [("anthropic_api", "claude-sonnet-5-5"), ("kilo", "nan/glm5.3-flash")],
    )
    rc, lines = it.check_family(TICKET, "candidate", w.destino, w.motor)
    assert rc == 1
    assert any("revisor" in line for line in lines)

    _commit(
        w.motor,
        ".agent/rules/common/vuelo_pilares.md",
        "| Pilar | Regla | Estado |\n|---|---|---|\n| P33 | familias | NO RATIFICADA |\n",
        "canon P33 no ratificado",
    )
    rc, lines = it.check_family(TICKET, "candidate", w.destino, w.motor)
    assert rc == 2
    assert "P33 no RATIFICADA" in lines[0]


def test_integrate_default_closure_invokes_family_check(tmp_path, monkeypatch):
    w = _world(tmp_path)
    calls = []

    def fail_family(*args):
        calls.append(args)
        return 1, ["FAIL familia cierre"]

    monkeypatch.setattr(it, "check_family", fail_family)
    rc, _lines = it.integrate(TICKET, "candidate", w.destino, w.motor)
    assert rc == 1
    assert calls
    assert _git(w.motor, "rev-parse", "HEAD") == w.base
    assert not (w.destino / ".agent" / "runtime" / "integration_receipts").exists()
    calls.clear()
    _git(w.motor, "merge", "--ff-only", "candidate")
    attest_rc, attest_lines = it.integrate(
        TICKET, w.tip, w.destino, w.motor, attest=True
    )
    assert attest_rc == 0, attest_lines
    assert not calls


def test_integrate_family_rc2_stops_merge_and_receipt(tmp_path, monkeypatch):
    w = _world(tmp_path)
    monkeypatch.setattr(
        it, "check_family", lambda *args: (2, ["NO VERIFICABLE familia"])
    )
    rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)
    assert rc == 2
    assert lines == ["NO VERIFICABLE familia"]
    assert _git(w.motor, "rev-parse", "HEAD") == w.base
    assert not it.receipt_path(w.destino, w.tip).exists()


def test_integrate_records_level_and_reasons_in_receipt(tmp_path):
    """A successful review is observable in the atomic integration receipt."""
    w = _world(tmp_path)
    rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)
    assert rc == 0, lines
    receipt = json.loads(it.receipt_path(w.destino, w.tip).read_text(encoding="utf-8"))
    assert receipt["level"] == "delta"
    assert receipt["reasons"]
    assert receipt["prev_level"] is None


def test_run_review_level_forwards_previous_level_and_optional_reason(
    tmp_path, monkeypatch
):
    """The subprocess receives the prior level and only a nonblank lower reason."""
    calls = []

    def fake_run(command, **kwargs):
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0, "NIVEL=delta\n", "")

    monkeypatch.setattr(it.subprocess, "run", fake_run)
    project_root = tmp_path / "destino"
    motor_root = tmp_path / "motor"

    it._run_review_level(
        TICKET,
        "base",
        "tip",
        project_root,
        motor_root,
        "completo",
        "  motivo de bajada  ",
    )
    command = calls[-1][0]
    assert command[command.index("--prev-level") + 1] == "completo"
    assert command[command.index("--lower-reason") + 1] == "  motivo de bajada  "

    it._run_review_level(TICKET, "base", "tip", project_root, motor_root)
    command_without_previous = calls[-1][0]
    assert "--prev-level" not in command_without_previous
    assert "--lower-reason" not in command_without_previous


def test_run_review_level_rejects_blank_lower_reason_without_subprocess(
    tmp_path, monkeypatch
):
    """A blank lower reason is rejected before the classifier subprocess runs."""
    calls = []

    def fake_run(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("no debe ejecutarse review_level")

    monkeypatch.setattr(it.subprocess, "run", fake_run)
    result = it._run_review_level(
        TICKET,
        "base",
        "tip",
        tmp_path / "destino",
        tmp_path / "motor",
        "completo",
        "   ",
    )
    assert result.rc == 2
    assert result.reasons == ("lower-reason-vacio",)
    assert calls == []


def test_run_review_level_rejects_lower_reason_without_previous_level(
    tmp_path, monkeypatch
):
    """A lower reason without prior state is rejected before the classifier runs."""
    calls = []

    def fake_run(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("no debe ejecutarse review_level")

    monkeypatch.setattr(it.subprocess, "run", fake_run)
    result = it._run_review_level(
        TICKET,
        "base",
        "tip",
        tmp_path / "destino",
        tmp_path / "motor",
        None,
        "motivo",
    )
    assert result.rc == 2
    assert result.reasons == ("lower-reason-sin-prev-level",)
    assert calls == []


def test_integrate_rejects_blank_lower_reason_without_merge_or_receipt(tmp_path):
    """A blank lower reason blocks integration before changing Git or writing a receipt."""
    w = _world(tmp_path)
    rc, lines = it.integrate(
        TICKET,
        "candidate",
        w.destino,
        w.motor,
        prev_level="completo",
        lower_reason="   ",
    )
    assert rc == 2
    assert lines == ["NO VERIFICABLE lower-reason-vacio"]
    assert _git(w.motor, "rev-parse", "HEAD") == w.base
    assert not it.receipt_path(w.destino, w.tip).exists()


def test_integrate_rejects_lower_reason_without_previous_level(tmp_path):
    """A lower reason without prior review state blocks before Git or receipt mutation."""
    w = _world(tmp_path)
    rc, lines = it.integrate(
        TICKET,
        "candidate",
        w.destino,
        w.motor,
        lower_reason="motivo",
    )
    assert rc == 2
    assert lines == ["NO VERIFICABLE lower-reason-sin-prev-level"]
    assert _git(w.motor, "rev-parse", "HEAD") == w.base
    assert not it.receipt_path(w.destino, w.tip).exists()


def test_main_rejects_blank_lower_reason_without_mutation(tmp_path, capsys):
    """The CLI reports the stable blank-reason failure before integration."""
    w = _world(tmp_path)
    rc = it.main(
        [
            "--ticket",
            TICKET,
            "--candidate",
            "candidate",
            "--project-root",
            str(w.destino),
            "--motor-root",
            str(w.motor),
            "--prev-level",
            "completo",
            "--lower-reason",
            "   ",
        ]
    )
    assert rc == 2
    assert capsys.readouterr().out.startswith("NO VERIFICABLE lower-reason-vacio")
    assert _git(w.motor, "rev-parse", "HEAD") == w.base
    assert not it.receipt_path(w.destino, w.tip).exists()


@pytest.mark.parametrize("cherry_pick", [False, True])
def test_integrate_forwards_previous_level_in_merge_modes(
    tmp_path, monkeypatch, cherry_pick
):
    """Both ff and cherry-pick pass prior review state to the classifier."""
    if cherry_pick:
        w = _non_ff_world(
            tmp_path,
            flight_change=("flight.txt", "vuelo\n", "avance independiente"),
        )
    else:
        w = _world(tmp_path)
    calls = []

    def fake_review(*args):
        calls.append(args)
        return review_level.Classification("delta", ("stub",), 0)

    monkeypatch.setattr(it, "_run_review_level", fake_review)
    rc, lines = it.integrate(
        TICKET,
        "candidate",
        w.destino,
        w.motor,
        cherry_pick=cherry_pick,
        prev_level="completo",
        lower_reason="motivo",
    )
    assert rc == 0, lines
    assert calls and calls[0][-2:] == ("completo", "motivo")


def test_attest_does_not_forward_previous_level_to_classifier(tmp_path, monkeypatch):
    """Attest mode never invokes review-level, even when prior state is supplied."""
    w = _world(tmp_path)
    _git(w.motor, "merge", "--ff-only", "candidate")

    def unexpected_review(*_args):
        raise AssertionError("attest no debe invocar review_level")

    monkeypatch.setattr(it, "_run_review_level", unexpected_review)
    rc, lines = it.integrate(
        TICKET,
        w.tip,
        w.destino,
        w.motor,
        attest=True,
        prev_level="completo",
        lower_reason="motivo",
    )
    assert rc == 0, lines


@pytest.mark.parametrize(
    ("previous", "calculated", "expected"),
    [
        ("delta", "delta", "delta"),
        ("delta", "completo", "completo"),
        ("completo", "completo", "completo"),
        ("completo", "delta", "completo"),
    ],
)
def test_run_review_level_preserves_monotonicity(
    tmp_path, monkeypatch, previous, calculated, expected
):
    """The wrapper forwards prior state so the canonical classifier applies monotonicity."""
    captured = {}

    def fake_run(command, **kwargs):
        captured["command"] = command
        previous_arg = None
        if "--prev-level" in command:
            previous_arg = command[command.index("--prev-level") + 1]
        reason = ""
        if "--lower-reason" in command:
            reason = command[command.index("--lower-reason") + 1]
        result = review_level.apply_previous_level(
            calculated, previous_level=previous_arg, lower_reason=reason
        )
        stdout = "NIVEL=" + result.level + "\n"
        stdout += "".join(f"RAZON={item}\n" for item in result.reasons)
        return subprocess.CompletedProcess(command, result.rc, stdout, "")

    monkeypatch.setattr(it.subprocess, "run", fake_run)
    result = it._run_review_level(
        TICKET,
        "base",
        "tip",
        tmp_path / "destino",
        tmp_path / "motor",
        previous,
    )
    assert result.level == expected
    assert "--prev-level" in captured["command"]


def test_run_review_level_allows_explicit_monotonicity_drop(tmp_path, monkeypatch):
    """A nonblank lower reason reaches the classifier and permits complete -> delta."""

    def fake_run(command, **kwargs):
        previous = command[command.index("--prev-level") + 1]
        reason = command[command.index("--lower-reason") + 1]
        result = review_level.apply_previous_level(
            "delta", previous_level=previous, lower_reason=reason
        )
        return subprocess.CompletedProcess(
            command, result.rc, f"NIVEL={result.level}\n", ""
        )

    monkeypatch.setattr(it.subprocess, "run", fake_run)
    result = it._run_review_level(
        TICKET,
        "base",
        "tip",
        tmp_path / "destino",
        tmp_path / "motor",
        "completo",
        "motivo explicito",
    )
    assert result.level == "delta"


def test_integrate_receipt_records_applied_previous_level(tmp_path):
    """A real classifier run persists level, reasons, and the input prior level."""
    w = _world(tmp_path)
    rc, lines = it.integrate(
        TICKET, "candidate", w.destino, w.motor, prev_level="completo"
    )
    assert rc == 0, lines
    receipt = json.loads(it.receipt_path(w.destino, w.tip).read_text(encoding="utf-8"))
    assert receipt["level"] == "completo"
    assert "nivel-no-baja-sin-motivo" in receipt["reasons"]
    assert receipt["prev_level"] == "completo"


def test_invalid_previous_level_blocks_merge_without_receipt(tmp_path):
    """An invalid previous level remains fail-closed before ff or receipt creation."""
    w = _world(tmp_path)
    rc, lines = it.integrate(
        TICKET, "candidate", w.destino, w.motor, prev_level="ilegible"
    )
    assert rc == 2, lines
    assert _git(w.motor, "rev-parse", "HEAD") == w.base
    assert not it.receipt_path(w.destino, w.tip).exists()


def test_integrate_review_level_rc2_blocks_ff_without_receipt(
    tmp_path, monkeypatch, capsys
):
    """A classifier rc2 blocks ff and prints its reason to stderr."""
    w = _world(tmp_path)
    monkeypatch.setattr(
        it,
        "_run_review_level",
        lambda *args: review_level.Classification(
            "completo", ("ticket-ausente-o-duplicado",), 2
        ),
    )
    rc, _lines = it.integrate(TICKET, "candidate", w.destino, w.motor)
    assert rc == 2
    assert _git(w.motor, "rev-parse", "HEAD") == w.base
    assert not it.receipt_path(w.destino, w.tip).exists()
    assert "ticket-ausente-o-duplicado" in capsys.readouterr().err


def test_integrate_grandfather_warning_is_reported(tmp_path, monkeypatch):
    w = _world(tmp_path)
    (w.destino / ".agent" / "collaboration" / f"FICHA_{TICKET}.md").write_text(
        f"titulo: {TICKET}\n", encoding="utf-8"
    )
    monkeypatch.setattr(it, "FROZEN_FAMILY_GRANDFATHER_IDS", (TICKET,))
    rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)
    assert rc == 0
    output = "\n".join(lines)
    assert "WARN grandfathered" in output
    assert TICKET in output
    assert any(line.startswith("OK integrate") for line in lines)
    assert "OK integrate" in output


def test_integrate_default_closure_enforces_real_family_violation(tmp_path):
    w = _family_world(
        tmp_path,
        [("codex", "gpt-5.6-luna"), ("kilo", "nan/glm5.3-flash")],
    )
    rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)
    assert rc == 1, lines
    assert any("autor" in line for line in lines)
    assert _git(w.motor, "rev-parse", "HEAD") == w.base
    assert not it.receipt_path(w.destino, w.tip).exists()


def test_family_grandfather_warn_frozen_list(tmp_path, monkeypatch, capsys):
    w = _family_world(tmp_path, [])
    ficha = w.destino / ".agent" / "collaboration" / f"FICHA_{TICKET}.md"
    ficha.unlink()
    monkeypatch.setattr(it, "FROZEN_FAMILY_GRANDFATHER_IDS", (TICKET,))
    rc = it.main(
        [
            "--ticket",
            TICKET,
            "--candidate",
            "candidate",
            "--project-root",
            str(w.destino),
            "--motor-root",
            str(w.motor),
            "--check-family",
        ]
    )
    assert rc == 0
    output = capsys.readouterr().out
    assert "WARN grandfathered" in output
    assert TICKET in output


def test_pre_corte_frozen_list_pins_ten_full_ids():
    assert it.FROZEN_FAMILY_GRANDFATHER_IDS == (
        "WOT-2026-161j",
        "WOT-2026-161k",
        "WOT-2026-161l",
        "WOT-2026-161m",
        "WOT-2026-161n",
        "WOT-2026-161o",
        "WOT-2026-161q",
        "WOT-2026-161r",
        "WOT-2026-161s",
        "WOT-2026-161t",
    )


def test_family_missing_declaration_outside_frozen_list(tmp_path, monkeypatch):
    w = _family_world(tmp_path, [])
    (w.destino / ".agent" / "collaboration" / f"FICHA_{TICKET}.md").unlink()
    monkeypatch.setattr(it, "FROZEN_FAMILY_GRANDFATHER_IDS", ())
    rc, lines = it.check_family(TICKET, "candidate", w.destino, w.motor)
    assert rc == 2
    assert "ficha ausente" in lines[0]


def test_family_missing_declaration_existing_ficha_is_grandfathered(
    tmp_path, monkeypatch
):
    w = _family_world(tmp_path, [])
    ficha = w.destino / ".agent" / "collaboration" / f"FICHA_{TICKET}.md"
    ficha.write_text(f"titulo: {TICKET}\n", encoding="utf-8")
    monkeypatch.setattr(it, "FROZEN_FAMILY_GRANDFATHER_IDS", (TICKET,))
    rc, lines = it.check_family(TICKET, "candidate", w.destino, w.motor)
    assert rc == 0
    assert "WARN grandfathered" in lines[0]
    assert TICKET in lines[0]

    monkeypatch.setattr(it, "FROZEN_FAMILY_GRANDFATHER_IDS", ())
    rc, lines = it.check_family(TICKET, "candidate", w.destino, w.motor)
    assert rc == 2
    assert "falta la clave" in lines[0]


def test_family_frozen_declared_without_canon_is_rc2(tmp_path, monkeypatch):
    w = _family_world(tmp_path, [])
    canon = ".agent/rules/common/vuelo_pilares.md"
    _git(w.motor, "rm", "--", canon)
    _git(w.motor, "commit", "-q", "-m", "remove canon for regression")
    monkeypatch.setattr(it, "FROZEN_FAMILY_GRANDFATHER_IDS", (TICKET,))
    rc, lines = it.check_family(TICKET, "candidate", w.destino, w.motor)
    assert rc == 2
    assert "WARN grandfathered" not in "\n".join(lines)


def test_family_frozen_malformed_declaration_is_rc2(tmp_path, monkeypatch):
    w = _family_world(tmp_path, [])
    (w.destino / ".agent" / "collaboration" / f"FICHA_{TICKET}.md").write_text(
        "autor_modelo: codex|gpt-5.6-luna\n"
        "autor_modelo: codex|gpt-5.6-luna\n"
        "revisor_modelo: claude|sonnet\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(it, "FROZEN_FAMILY_GRANDFATHER_IDS", (TICKET,))
    rc, lines = it.check_family(TICKET, "candidate", w.destino, w.motor)
    assert rc == 2
    assert "repetida" in lines[0]
    assert "WARN grandfathered" not in "\n".join(lines)


def test_family_duplicate_keys_rc2(tmp_path):
    w = _family_world(tmp_path, [])
    (w.destino / ".agent" / "collaboration" / f"FICHA_{TICKET}.md").write_text(
        "autor_modelo: codex|gpt-5.6-luna\n"
        "autor_modelo: codex|gpt-5.6-luna\n"
        "revisor_modelo: claude|sonnet\n",
        encoding="utf-8",
    )
    rc, lines = it.check_family(TICKET, "candidate", w.destino, w.motor)
    assert rc == 2
    assert "repetida" in lines[0]


def test_family_duplicate_keys_control_positive(tmp_path):
    w = _family_world(
        tmp_path,
        [("nan_api", "deepseek-v4-flash"), ("kilo", "nan/glm5.3-flash")],
    )
    ficha = w.destino / ".agent" / "collaboration" / f"FICHA_{TICKET}.md"
    ficha.write_text(
        "autor_modelo: codex|gpt-5.6-luna\nrevisor_modelo: claude|sonnet\n",
        encoding="utf-8",
    )
    rc, lines = it.check_family(TICKET, "candidate", w.destino, w.motor)
    assert rc == 0
    assert "repetida" not in "\n".join(lines)


# integrar - positivo
def test_integrate_ff_merges_the_audited_tip_and_writes_the_receipt(tmp_path):
    w = _world(tmp_path)
    rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)
    assert rc == 0, lines
    assert lines[0].startswith("OK integrate"), lines
    assert _git(w.motor, "rev-parse", "HEAD") == w.tip
    assert it.receipt_problem(w.destino, w.tip) is None
    receipt = json.loads(it.receipt_path(w.destino, w.tip).read_text(encoding="utf-8"))
    assert receipt["mode"] == "integrate" and receipt["merged"] is True
    assert receipt["base_head"] == w.base and receipt["head_after"] == w.tip
    # el recibo vive FUERA del motor: ningun fichero nuevo, tracked ni no versionado
    assert _git(w.motor, "status", "--porcelain") == ""


def test_m02_cherry_pick_non_ff_writes_receipt_by_integrated_head(tmp_path):
    w = _non_ff_world(
        tmp_path,
        flight_change=("flight.txt", "vuelo\n", "avance independiente del vuelo"),
    )
    head_before = _git(w.motor, "rev-parse", "HEAD")

    rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor, cherry_pick=True)

    assert rc == 0, lines
    head_after = _git(w.motor, "rev-parse", "HEAD")
    assert head_after != head_before
    assert _git(w.motor, "rev-parse", "candidate") == w.tip
    receipt_path = it.receipt_path(w.destino, head_after)
    assert receipt_path.is_file()
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt["mode"] == "cherry-pick"
    assert receipt["audited_tip"] == w.tip
    assert receipt["merge_base"] == w.base
    expected_paths = set(
        _git(w.motor, "diff", "--name-only", w.base, w.tip).splitlines()
    )
    assert set(receipt["blobs"]) == expected_paths
    assert it.receipt_problem(w.destino, head_after) is None

    receipts_before = sorted((w.destino / it.RECEIPTS_REL).glob("*.json"))
    ff_rc, ff_lines = it.integrate(TICKET, "candidate", w.destino, w.motor)
    assert ff_rc == 1
    assert "no es un ff" in ff_lines[0]
    assert _git(w.motor, "rev-parse", "HEAD") == head_after
    assert sorted((w.destino / it.RECEIPTS_REL).glob("*.json")) == receipts_before


def test_m03_cherry_pick_conflict_aborts_without_head_or_receipt(tmp_path):
    w = _non_ff_world(
        tmp_path,
        candidate_change=(
            "docs/fuente.md",
            "# candidato\n",
            f"{TICKET}: cambio conflictivo",
        ),
        flight_change=(
            "docs/fuente.md",
            "# vuelo\n",
            "cambio conflictivo del vuelo",
        ),
    )
    head_before = _git(w.motor, "rev-parse", "HEAD")

    rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor, cherry_pick=True)

    assert rc == 1, lines
    assert _git(w.motor, "rev-parse", "HEAD") == head_before
    assert _git(w.motor, "status", "--porcelain") == ""
    cherry_pick_head = Path(
        _git(w.motor, "rev-parse", "--git-path", "CHERRY_PICK_HEAD")
    )
    if not cherry_pick_head.is_absolute():
        cherry_pick_head = w.motor / cherry_pick_head
    assert not cherry_pick_head.exists()
    assert not (w.destino / it.RECEIPTS_REL).exists()


def test_m04_cherry_pick_rejects_different_blobs_and_restores_head(tmp_path):
    w = _non_ff_world(
        tmp_path,
        source_content=(
            "linea 1\nlinea 2\nlinea 3\nlinea 4\nlinea 5\n"
            "linea 6\nlinea 7\nlinea 8\nlinea 9\nlinea 10\n"
        ),
        candidate_change=(
            "docs/fuente.md",
            (
                "linea 1\ncandidato\nlinea 3\nlinea 4\nlinea 5\n"
                "linea 6\nlinea 7\nlinea 8\nlinea 9\nlinea 10\n"
            ),
            f"{TICKET}: cambio de candidato",
        ),
        flight_change=(
            "docs/fuente.md",
            (
                "linea 1\nlinea 2\nlinea 3\nlinea 4\nlinea 5\n"
                "linea 6\nlinea 7\nlinea 8\nvuelo\nlinea 10\n"
            ),
            "cambio independiente en la misma ruta",
        ),
    )
    head_before = _git(w.motor, "rev-parse", "HEAD")

    rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor, cherry_pick=True)

    assert rc == 1, lines
    assert "docs/fuente.md" in "\n".join(lines)
    assert _git(w.motor, "rev-parse", "HEAD") == head_before
    assert _git(w.motor, "status", "--porcelain") == ""
    assert not (w.destino / it.RECEIPTS_REL).exists()

    clean_root = tmp_path / "clean"
    clean_root.mkdir()
    clean_world = _non_ff_world(
        clean_root,
        source_content=(
            "linea 1\nlinea 2\nlinea 3\nlinea 4\nlinea 5\n"
            "linea 6\nlinea 7\nlinea 8\nlinea 9\nlinea 10\n"
        ),
        candidate_change=(
            "docs/fuente.md",
            (
                "linea 1\ncandidato\nlinea 3\nlinea 4\nlinea 5\n"
                "linea 6\nlinea 7\nlinea 8\nlinea 9\nlinea 10\n"
            ),
            f"{TICKET}: cambio de candidato",
        ),
        flight_change=("flight.txt", "vuelo\n", "avance en otra ruta"),
    )
    clean_rc, clean_lines = it.integrate(
        TICKET, "candidate", clean_world.destino, clean_world.motor, cherry_pick=True
    )
    assert clean_rc == 0, clean_lines
    clean_head = _git(clean_world.motor, "rev-parse", "HEAD")
    clean_receipt = it.receipt_path(clean_world.destino, clean_head)
    assert clean_receipt.is_file()
    assert (
        json.loads(clean_receipt.read_text(encoding="utf-8"))["mode"] == "cherry-pick"
    )


def test_m05_cherry_pick_audits_before_applying_and_blocks_without_evidence(tmp_path):
    w = _non_ff_world(
        tmp_path,
        evidence=False,
        flight_change=("flight.txt", "vuelo\n", "avance independiente del vuelo"),
    )
    head_before = _git(w.motor, "rev-parse", "HEAD")

    rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor, cherry_pick=True)

    assert rc == 1, lines
    assert "audit del bucle en rojo" in lines[0]
    assert _git(w.motor, "rev-parse", "HEAD") == head_before
    assert not (w.destino / it.RECEIPTS_REL).exists()


@pytest.mark.integration
def test_m01_real_gitleaks_ticket_finding_blocks_before_merge_and_redacts(
    tmp_path, _real_gitleaks
):
    """M01/M05: requiere Gitleaks real 8.30.1 y no filtra el secreto sintético."""
    w = _world(tmp_path, ticket_payload=_AWS_SYNTHETIC_SECRET)
    _write_default_gitleaks_config(w.motor)

    rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)

    assert rc == 1, lines
    assert _git(w.motor, "rev-parse", "HEAD") == w.base
    assert not (w.destino / it.RECEIPTS_REL).exists()
    assert _AWS_SYNTHETIC_SECRET not in "\n".join(lines)


@pytest.mark.integration
def test_m02_real_gitleaks_clean_window_preserves_integration(tmp_path, _real_gitleaks):
    """M02: requiere Gitleaks real 8.30.1 y conserva el flujo limpio."""
    w = _world(tmp_path)
    _write_default_gitleaks_config(w.motor)

    rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)

    assert rc == 0, lines
    assert _git(w.motor, "rev-parse", "HEAD") == w.tip
    assert it.receipt_problem(w.destino, w.tip) is None


@pytest.mark.integration
def test_m03_real_gitleaks_secret_before_window_does_not_block(
    tmp_path, _real_gitleaks
):
    """M03: requiere Gitleaks real 8.30.1 y excluye secretos anteriores a HEAD."""
    w = _world(tmp_path, base_secret=_AWS_SYNTHETIC_SECRET)
    _write_default_gitleaks_config(w.motor)

    rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)

    assert rc == 0, lines
    assert _git(w.motor, "rev-parse", "HEAD") == w.tip
    assert it.receipt_problem(w.destino, w.tip) is None


@pytest.mark.integration
@pytest.mark.parametrize("failure", ["unavailable", "version", "config"])
def test_m04_ticket_gitleaks_infrastructure_failures_are_rc2(
    tmp_path, monkeypatch, failure
):
    """M04: cada fallo de infraestructura del gate bloquea sin ff ni recibo."""
    w = _world(tmp_path)
    _write_default_gitleaks_config(w.motor)

    if failure == "config":
        monkeypatch.setattr(vua, "_gitleaks_config_is_valid", lambda _path: False)

    def runner(args):
        if failure == "unavailable":
            raise FileNotFoundError("gitleaks")
        if list(args) == ["version"]:
            return 0, "8.30.0\n" if failure == "version" else "8.30.1\n", ""
        raise AssertionError("Gitleaks no debe escanear con configuración inválida")

    monkeypatch.setattr(vua, "_default_gitleaks_runner", lambda _root: runner)
    rc, _lines = it.integrate(TICKET, "candidate", w.destino, w.motor)

    assert rc == 2
    assert _git(w.motor, "rev-parse", "HEAD") == w.base
    assert not (w.destino / it.RECEIPTS_REL).exists()


def test_audit_in_red_blocks_the_merge_and_leaves_no_receipt(tmp_path):
    """Control del positivo: el MISMO mundo sin evidencia no integra."""
    w = _world(tmp_path, evidence=False)
    rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)
    assert rc == 1, lines
    assert "audit del bucle en rojo" in lines[0]
    assert _git(w.motor, "rev-parse", "HEAD") == w.base
    assert not it.receipt_path(w.destino, w.tip).exists()


def test_evidence_on_a_non_tip_commit_does_not_integrate(tmp_path):
    """DoD (5): el bucle sobre el PRIMER commit no acredita el estado final."""
    w = _world(tmp_path, evidence=False)
    first = _git(w.cand, "rev-parse", "HEAD~1")
    _write_evidence(w.destino, first)
    rc, _lines = it.integrate(TICKET, "candidate", w.destino, w.motor)
    assert rc == 1
    assert _git(w.motor, "rev-parse", "HEAD") == w.base


def test_commit_after_the_tip_that_does_not_cite_the_ticket_is_not_integrated(tmp_path):
    w = _world(tmp_path)
    _commit(w.cand, "src/c.py", "x = 3", "arreglo sin ticket")
    rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)
    assert rc == 1 and "sin auditar" in lines[0], lines
    assert _git(w.motor, "rev-parse", "HEAD") == w.base


# auto-integracion desde el clon candidato
def test_self_integration_runs_the_wrapper_from_a_checkout_the_flight_does_not_have(
    tmp_path,
):
    """El wrapper vive en el tip que se mergea: el worktree del vuelo no lo tiene. Se corre
    por RUTA desde fuera del vuelo, con cwd en el motor (sin --motor-root)."""
    w = _world(tmp_path)
    assert not (w.motor / "scripts" / "flight" / "integrate_ticket.py").exists()
    _write_default_gitleaks_config(w.motor)
    r = _run(w)
    assert r.returncode == 0, r.stdout + r.stderr
    assert r.stdout.splitlines()[0].startswith("OK integrate"), r.stdout
    assert _git(w.motor, "rev-parse", "HEAD") == w.tip
    assert it.receipt_problem(w.destino, w.tip) is None


def test_self_integration_with_audit_in_red_leaves_head_and_receipts_intact(tmp_path):
    w = _world(tmp_path, evidence=False)
    r = _run(w)
    assert r.returncode == 1, r.stdout + r.stderr
    assert _git(w.motor, "rev-parse", "HEAD") == w.base
    assert not (w.destino / it.RECEIPTS_REL).exists()


# fail-closed - rc 2
@pytest.mark.parametrize("variant", ["no_flag", "no_agent_dir"])
def test_missing_project_root_is_rc2_without_merge(tmp_path, capsys, variant):
    w = _world(tmp_path)
    argv = [
        "--ticket",
        TICKET,
        "--candidate",
        "candidate",
        "--motor-root",
        str(w.motor),
    ]
    if variant == "no_agent_dir":
        argv += ["--project-root", str(tmp_path / "vacio")]
    rc = it.main(argv)
    assert rc == 2
    assert capsys.readouterr().out.startswith("NO VERIFICABLE")
    assert _git(w.motor, "rev-parse", "HEAD") == w.base


def test_dirty_tracked_tree_is_rc2_but_untracked_files_do_not_block(tmp_path):
    w = _world(tmp_path)
    (w.motor / "extra_coord.txt").write_text("no versionado", encoding="utf-8")
    (w.motor / "README.md").write_text("# editado", encoding="utf-8")
    rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)
    assert rc == 2 and "sucio" in lines[0], lines
    assert _git(w.motor, "rev-parse", "HEAD") == w.base
    _git(w.motor, "checkout", "--", "README.md")
    rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)
    assert rc == 0, lines


# attest
def test_attest_audits_an_already_integrated_tip_without_merging(tmp_path):
    w = _world(tmp_path)
    _git(w.motor, "merge", "--ff-only", "candidate")
    rc, lines = it.integrate(TICKET, w.tip, w.destino, w.motor, attest=True)
    assert rc == 0 and lines[0].startswith("OK attest"), lines
    receipt = json.loads(it.receipt_path(w.destino, w.tip).read_text(encoding="utf-8"))
    assert receipt["mode"] == "attest" and receipt["merged"] is False
    assert _git(w.motor, "rev-parse", "HEAD") == w.tip


def test_attest_of_a_tip_that_is_not_an_ancestor_of_head_fails_without_receipt(
    tmp_path,
):
    w = _world(tmp_path)
    rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor, attest=True)
    assert rc == 1 and "no es ancestro" in lines[0], lines
    assert not it.receipt_path(w.destino, w.tip).exists()


# el recibo y su lector
def _receipt(sha: str, **over) -> dict:
    base = {
        "schema": 1,
        "ticket": TICKET,
        "tip": sha,
        "base_head": "b" * 40,
        "head_after": sha,
        "mode": "integrate",
        "merged": True,
        "audit_ok": True,
        "debt": None,
        "ts": "2026-10-30T19:00:00+00:00",
    }
    return {**base, **over}


@pytest.mark.parametrize(
    ("override", "fragment"),
    [
        ({"audit_ok": False}, "audit_ok"),
        ({"schema": 2}, "schema"),
        ({"tip": "e" * 40}, "tip"),
        ({"mode": "manual"}, "modo"),
        ({"head_after": ""}, "head_after"),
    ],
)
def test_receipt_problem_rejects_each_invalid_receipt(tmp_path, override, fragment):
    tip = "a" * 40
    assert it.receipt_problem(tmp_path, tip) == "sin recibo"
    it.write_receipt(tmp_path, _receipt(tip))
    assert it.receipt_problem(tmp_path, tip) is None  # control positivo
    it.receipt_path(tmp_path, tip).write_text(
        json.dumps(_receipt(tip, **override)), encoding="utf-8"
    )
    assert fragment in (it.receipt_problem(tmp_path, tip) or "")


def test_unreadable_receipt_is_a_problem_not_a_crash(tmp_path):
    tip = "a" * 40
    path = it.receipt_path(tmp_path, tip)
    path.parent.mkdir(parents=True)
    path.write_text("{no json", encoding="utf-8")
    assert "ilegible" in (it.receipt_problem(tmp_path, tip) or "")


def test_required_receipt_shas_skips_repo_destino_and_dedups():
    text = (
        f"{'a' * 40} code phase=MANAGER_REVIEW delivery_authority=repo_motor "
        "source=session-close\n"
        f"{'b' * 40} code delivery_authority=repo_destino source=session-close\n"
        "# comentario\n"
        f"{'a' * 40} code\n"
        f"{'c' * 40} code\n"
    )
    assert it.required_receipt_shas(text) == ["a" * 40, "c" * 40]


def test_verify_receipts_exempts_declared_debt_and_demands_the_rest(
    tmp_path, monkeypatch
):
    debt, other = "d" * 40, "f" * 40
    monkeypatch.setitem(cle.HISTORIC_LOOP_DEBT, debt, "WOT-2026-143b")
    text = f"{debt} code\n{other} code\n"
    problems, notes = it.verify_receipts(tmp_path, text, None)
    assert problems == [f"{other}: sin recibo"]
    assert any("143b" in n for n in notes)
    it.write_receipt(tmp_path, _receipt(other))
    problems, _notes = it.verify_receipts(tmp_path, text, None)
    assert problems == []


def test_verify_receipts_rejects_a_tip_that_left_the_motor_head(tmp_path):
    w = _world(
        tmp_path
    )  # el candidato NO esta integrado: su tip no es ancestro del HEAD
    it.write_receipt(w.destino, _receipt(w.tip))
    problems, _notes = it.verify_receipts(w.destino, f"{w.tip} code\n", w.motor)
    assert problems and "ancestro" in problems[0]
    _git(w.motor, "merge", "--ff-only", "candidate")
    assert it.verify_receipts(w.destino, f"{w.tip} code\n", w.motor)[0] == []


def test_m06_loop_accreditation_uses_audited_tip_and_fails_closed_mutants(
    tmp_path, monkeypatch
):
    w = _non_ff_world(
        tmp_path,
        flight_change=("flight.txt", "vuelo\n", "avance independiente del vuelo"),
    )
    _git(w.motor, "cherry-pick", f"{w.base}..{w.tip}")
    head_after = _git(w.motor, "rev-parse", "HEAD")
    paths = _git(w.motor, "diff", "--name-only", w.base, w.tip).splitlines()
    blobs = {path: _git(w.motor, "rev-parse", f"{w.tip}:{path}") for path in paths}
    it.write_receipt(
        w.destino,
        _receipt(
            head_after,
            mode="cherry-pick",
            merged=True,
            audited_tip=w.tip,
            merge_base=w.base,
            blobs=blobs,
        ),
    )
    monkeypatch.chdir(w.motor)

    assert it.audited_sha_for(w.destino, head_after, w.motor) == w.tip
    assert it.audited_sha_for(w.destino, head_after) == w.tip
    dtype = {head_after: "code"}
    phase = {head_after: "MANAGER_REVIEW"}
    authority = {head_after: "repo_motor"}
    assert (
        pp._loop_accreditation_failures(
            w.destino,
            [head_after],
            dtype,
            per_commit_phase=phase,
            per_commit_authority=authority,
        )
        == []
    )

    receipt_path = it.receipt_path(w.destino, head_after)
    receipt_path.unlink()
    assert pp._loop_accreditation_failures(
        w.destino,
        [head_after],
        dtype,
        per_commit_phase=phase,
        per_commit_authority=authority,
    )

    receipt = _receipt(
        head_after,
        mode="cherry-pick",
        merged=True,
        audited_tip=w.tip,
        merge_base=w.base,
        blobs={paths[0]: "0" * 40, **{path: blobs[path] for path in paths[1:]}},
    )
    it.write_receipt(w.destino, receipt)
    assert pp._loop_accreditation_failures(
        w.destino,
        [head_after],
        dtype,
        per_commit_phase=phase,
        per_commit_authority=authority,
    )

    receipt["blobs"] = blobs
    it.write_receipt(w.destino, receipt)
    scorecard = w.destino / ".agent" / "runtime" / "ensemble" / "scorecard.jsonl"
    scorecard.write_text(
        scorecard.read_text(encoding="utf-8").replace(w.tip, "0" * 40),
        encoding="utf-8",
    )
    assert pp._loop_accreditation_failures(
        w.destino,
        [head_after],
        dtype,
        per_commit_phase=phase,
        per_commit_authority=authority,
    )


def test_m07_verify_receipts_accepts_cherry_pick_and_rejects_missing_fields(tmp_path):
    w = _world(tmp_path)
    _git(w.motor, "cherry-pick", f"{w.base}..{w.tip}")
    head_after = _git(w.motor, "rev-parse", "HEAD")
    paths = _git(w.motor, "diff", "--name-only", w.base, w.tip).splitlines()
    blobs = {path: _git(w.motor, "rev-parse", f"{w.tip}:{path}") for path in paths}
    receipt = _receipt(
        head_after,
        mode="cherry-pick",
        merged=True,
        audited_tip=w.tip,
        merge_base=w.base,
        blobs=blobs,
    )
    it.write_receipt(w.destino, receipt)

    assert it.verify_receipts(w.destino, f"{head_after} code\n", w.motor)[0] == []

    receipt.pop("audited_tip")
    it.write_receipt(w.destino, receipt)
    problems, _ = it.verify_receipts(w.destino, f"{head_after} code\n", w.motor)
    assert problems and "audited_tip" in problems[0]

    receipt["audited_tip"] = w.tip
    receipt.pop("blobs")
    it.write_receipt(w.destino, receipt)
    problems, _ = it.verify_receipts(w.destino, f"{head_after} code\n", w.motor)
    assert problems and "blobs" in problems[0]


@pytest.mark.integration
def test_m10_cherry_pick_gitleaks_blocks_secret_and_clean_control_passes(
    tmp_path, _real_gitleaks
):
    secret_root = tmp_path / "secret"
    secret_root.mkdir()
    secret_world = _non_ff_world(
        secret_root,
        ticket_payload=_AWS_SYNTHETIC_SECRET,
        flight_change=("flight.txt", "vuelo\n", "avance independiente del vuelo"),
    )
    _write_default_gitleaks_config(secret_world.motor)
    head_before = _git(secret_world.motor, "rev-parse", "HEAD")

    red = _run(secret_world, "--cherry-pick")

    assert red.returncode == 1, red.stdout + red.stderr
    assert _git(secret_world.motor, "rev-parse", "HEAD") == head_before
    assert _AWS_SYNTHETIC_SECRET not in red.stdout + red.stderr
    assert not (secret_world.destino / it.RECEIPTS_REL).exists()

    clean_root = tmp_path / "clean"
    clean_root.mkdir()
    clean_world = _non_ff_world(
        clean_root,
        flight_change=("flight.txt", "vuelo\n", "avance independiente del vuelo"),
    )
    _write_default_gitleaks_config(clean_world.motor)

    green = _run(clean_world, "--cherry-pick")

    assert green.returncode == 0, green.stdout + green.stderr
    clean_head = _git(clean_world.motor, "rev-parse", "HEAD")
    assert it.receipt_path(clean_world.destino, clean_head).is_file()


# el paso de cierre - barrera
def _step(project_root: Path, targets: Path, dry_run: bool = False) -> StepResult:
    return gates.step_integration_receipts(
        project_root, dry_run, targets_path=targets, step_result_cls=StepResult
    )


def test_step_fails_blocking_when_a_target_has_no_receipt_and_passes_with_it(tmp_path):
    """M2: sin el paso, un objetivo sin recibo cruza el cierre en silencio."""
    targets = tmp_path / "loop_execution_targets.txt"
    tip = "a" * 40
    targets.write_text(f"{tip} code source=session-close\n", encoding="utf-8")
    red = _step(tmp_path, targets)
    assert red.status == "FAIL" and red.blocking is True
    assert tip in red.detail and "integrate_ticket.py" in red.detail
    it.write_receipt(tmp_path, _receipt(tip))
    green = _step(tmp_path, targets)
    assert green.status == "PASS" and green.blocking is True, green.detail


def test_step_exempts_declared_debt_and_names_it(tmp_path, monkeypatch):
    sha = "d" * 40
    monkeypatch.setitem(cle.HISTORIC_LOOP_DEBT, sha, "WOT-2026-143b")
    targets = tmp_path / "t.txt"
    targets.write_text(f"{sha} code\n", encoding="utf-8")
    res = _step(tmp_path, targets)
    assert res.status == "PASS" and "WOT-2026-143b" in res.detail, res.detail


def test_step_skips_in_dry_run_and_without_targets_but_never_reads_an_unreadable_file_as_empty(
    tmp_path,
):
    targets = tmp_path / "t.txt"
    assert _step(tmp_path, targets).status == "SKIP"
    assert _step(tmp_path, targets).blocking is False
    targets.write_text(f"{'a' * 40} code\n", encoding="utf-8")
    assert _step(tmp_path, targets, dry_run=True).status == "SKIP"
    broken = tmp_path / "dir_instead_of_file"
    broken.mkdir()
    res = _step(tmp_path, broken)
    assert res.status == "FAIL" and res.blocking is True


def test_closeout_wrapper_reads_the_targets_file_the_writer_writes(tmp_path):
    from scripts import session_closeout as sc

    targets = tmp_path / sc.LOOP_EXECUTION_TARGETS_REL
    targets.parent.mkdir(parents=True)
    tip = "a" * 40
    targets.write_text(f"{tip} code source=session-close\n", encoding="utf-8")
    assert sc._step_integration_receipts(tmp_path, False).status == "FAIL"
    it.write_receipt(tmp_path, _receipt(tip))
    assert sc._step_integration_receipts(tmp_path, False).status == "PASS"
    assert sc._step_integration_receipts(tmp_path, True).status == "SKIP"


def test_integrate_fails_when_pilares_views_stale(tmp_path):
    """Verify integrate() aborts before merging when pilares views are not fresh (WOT-2026-219b)."""
    w = _world(tmp_path, stale_views=True)
    rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)
    assert rc == 1, lines
    assert "vistas de pilares no frescas" in lines[0]
    assert _git(w.motor, "rev-parse", "HEAD") == w.base
    assert not it.receipt_path(w.destino, w.tip).exists()


def test_integrate_fails_when_pilares_views_dir_missing(tmp_path):
    """Verify integrate() aborts before merging when canon exists but views dir is missing (WOT-2026-219b)."""
    w = _world(tmp_path, views=False)
    assert not (w.motor / "prompts" / "vuelo_pilares_views").exists()
    assert (w.motor / ".agent" / "rules" / "common" / "vuelo_pilares.md").exists()
    rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)
    assert rc == 1, lines
    assert "vistas de pilares no frescas o ausentes" in lines[0]
    assert _git(w.motor, "rev-parse", "HEAD") == w.base
    assert not it.receipt_path(w.destino, w.tip).exists()


def _citation_source(*, include_f2: bool = False) -> str:
    """Before: se necesita una fuente pequena para recibos de PRIMARY_SOURCE.

    During: construye el contenido ASCII con el ancla en una linea conocida.
    After: devuelve el fichero de fixture solicitado.
    """
    if include_f2:
        return "f1\nk1\nk2\nk3\nf2\nk4\nk5\nk6\ndef ancla():\n    return 1\n"
    return "a1\na2\na3\na4\na5\na6\na7\ndef ancla():\n    return 1\n"


def _add_alta_231v(
    w: World,
    monkeypatch,
    *,
    ticket: str = "WOT-2026-998a",
    linea: int,
    texto: str = "def ancla():",
    universo: str | None = None,
) -> str:
    """Before: ``w.destino`` es un repo con la fila base del ticket.

    During: fija el corte en HEAD, anade solo fila y ficha y crea el commit de
        alta con un recibo PRIMARY_SOURCE_CHECK valido.
    After: devuelve el SHA completo del commit de alta.
    """
    cutoff = _git(w.destino, "rev-parse", "HEAD")
    monkeypatch.setattr(cba, "PRIMARY_SOURCE_CUTOFF_SHA", cutoff)
    backlog = w.destino / ".agent" / "collaboration" / "backlog.md"
    backlog.write_text(
        backlog.read_text(encoding="utf-8") + f"| Media | {ticket} | fixture |\n",
        encoding="utf-8",
    )
    root = universo or "{herramienta: 1}"
    ficha = (
        "delivery_authority: repo_motor\n"
        "autor_modelo: codex|gpt-5.6-luna\n"
        "revisor_modelo: claude|sonnet\n"
        "DECISION DE PROCESO: prueba\n"
        "PRIMARY_SOURCE_CHECK:\n"
        f"  candidato_id: {ticket}\n"
        "  estado: TIPIFICADA-FORMA\n"
        f"  universo: {root}\n"
        "  conteo_total: 1\n"
        "  comando: 'git grep'\n"
        "  cwd: '.'\n"
        "  root: 'repo_motor'\n"
        "  fecha: '2026-12-24'\n"
        "  rc: 0\n"
        f"  citas: [{{ruta: herramienta/citada.py, linea: {linea}, texto: '{texto}'}}]\n"
    )
    ficha_path = w.destino / ".agent" / "collaboration" / f"FICHA_{ticket}.md"
    ficha_path.write_text(ficha, encoding="utf-8")
    _git(w.destino, "add", "--", ".agent/collaboration/backlog.md", str(ficha_path))
    _git(w.destino, "commit", "-q", "-m", f"alta {ticket}")
    return _git(w.destino, "rev-parse", "HEAD")


def _citation_integrate(w: World, monkeypatch, **kwargs):
    """Before: ``w`` contiene un caso aislado de la puerta de citas.

    During: desactiva solo focales para mantener la prueba centrada en 231v.
    After: devuelve el resultado real de ``integrate``.
    """
    monkeypatch.setattr(it, "_ticket_window_focales_gate", lambda *args: (0, []))
    return it.integrate(TICKET, "candidate", w.destino, w.motor, **kwargs)


def test_231v_v01_moved_cited_line_blocks_ff(tmp_path, monkeypatch):
    """Before: una alta valida cita la linea 8 de una fuente del motor.

    During: el candidato inserta una linea antes del ancla y se integra en ff.
    After: rc 1, sin recibo, con diagnostico de desplazamiento.
    """
    w = _non_ff_world(
        tmp_path,
        extra_base_files={"herramienta/citada.py": _citation_source()},
        candidate_change=(
            "herramienta/citada.py",
            "arriba\n" + _citation_source(),
            f"{TICKET}: mueve ancla",
        ),
    )
    sha = _add_alta_231v(w, monkeypatch, linea=8)
    rc, lines = _citation_integrate(w, monkeypatch)
    assert rc == 1
    assert lines[0].startswith("FAIL citas:")
    assert lines[0] == "FAIL citas: el candidato rompe 1 cita(s) que en HEAD estan bien"
    assert f"ALTA WOT-2026-998a (commit {sha[:12]})" in "\n".join(lines)
    assert "queda en la linea 9" in "\n".join(lines)
    assert "no desplazar esa linea" in "\n".join(lines)
    assert "Enmendar la ficha del alta NO lo arregla." in "\n".join(lines)
    assert _git(w.motor, "rev-parse", "HEAD") == w.base
    assert not it.receipt_path(w.destino, w.tip).exists()


def test_231v_v02_cherry_pick_judges_the_resultant_tree(tmp_path, monkeypatch):
    """Before: HEAD y candidato conservan el ancla en la linea 8 por separado.

    During: cada rama quita una linea distinta y la vista cherry-pick las quita ambas.
    After: el arbol resultante queda rojo y bloquea rc 1.
    """
    w = _non_ff_world(
        tmp_path,
        extra_base_files={"herramienta/citada.py": _citation_source(include_f2=True)},
        candidate_change=(
            "herramienta/citada.py",
            "k1\nk2\nk3\nf2\nk4\nk5\nk6\ndef ancla():\n    return 1\n",
            f"{TICKET}: quita f1",
        ),
        flight_change=(
            "herramienta/citada.py",
            "f1\nk1\nk2\nk3\nk4\nk5\nk6\ndef ancla():\n    return 1\n",
            "quita f2",
        ),
    )
    sha = _add_alta_231v(w, monkeypatch, linea=8)
    head_before = _git(w.motor, "rev-parse", "HEAD")
    rc, lines = _citation_integrate(w, monkeypatch, cherry_pick=True)
    assert rc == 1
    assert lines[0].startswith("FAIL citas:")
    assert f"ALTA WOT-2026-998a (commit {sha[:12]})" in "\n".join(lines)
    assert "queda en la linea 7" in "\n".join(lines)
    assert _git(w.motor, "rev-parse", "HEAD") == head_before


def test_231v_v03_inherited_red_is_only_a_warning(tmp_path, monkeypatch):
    """Before: HEAD ya no contiene el texto citado por el alta.

    During: el candidato no modifica la fuente.
    After: la rotura heredada solo genera un aviso y rc 0.
    """
    w = _non_ff_world(
        tmp_path, extra_base_files={"herramienta/citada.py": _citation_source()}
    )
    _add_alta_231v(w, monkeypatch, linea=3)
    rc, lines = _citation_integrate(w, monkeypatch)
    assert rc == 0
    assert any(
        line.startswith("AVISO cita ya rota en HEAD: ALTA WOT-2026-998a")
        for line in lines
    )


def test_231v_v04_untouched_citation_is_silent(tmp_path, monkeypatch):
    """Before: la alta cita una linea estable del motor.

    During: el candidato no toca la fuente ni el inventario.
    After: la puerta queda verde y silenciosa.
    """
    w = _non_ff_world(
        tmp_path, extra_base_files={"herramienta/citada.py": _citation_source()}
    )
    _add_alta_231v(w, monkeypatch, linea=8)
    rc, lines = _citation_integrate(w, monkeypatch)
    assert rc == 0
    assert not any(line.startswith("AVISO") for line in lines)


@pytest.mark.parametrize("case", ["ambigua", "sin-ancla"], ids=["ambigua", "sin-ancla"])
def test_231v_v05_inventory_ambiguous_or_missing_anchor_blocks(
    tmp_path, monkeypatch, case
):
    """Before: el inventario cita una ancla de script por ruta y linea.

    During: el candidato vuelve la ancla ambigua o la elimina.
    After: rc 1 nombra el productor y exige reanclar la cita.
    """
    registry = "productores:\n  - script_linea: 'herramienta/citada.py:8'\n    script_contiene: 'def ancla'\n"
    changed = (
        "a1\ndef ancla():\ndef ancla():\na2\na3\na4\na5\na6\na7\n"
        if case == "ambigua"
        else "a1\na2\na3\na4\na5\na6\na7\ndef otra():\n"
    )
    w = _non_ff_world(
        tmp_path,
        extra_base_files={
            "herramienta/citada.py": _citation_source(),
            ".agent/config/producer_registry.yaml": registry,
        },
        candidate_change=(
            "herramienta/citada.py",
            changed,
            f"{TICKET}: rompe productor",
        ),
    )
    rc, lines = _citation_integrate(w, monkeypatch)
    assert rc == 1
    assert lines[0].startswith("FAIL citas:")
    assert any(line.startswith("  PRODUCTOR ") for line in lines)
    assert "reanclar la cita" in "\n".join(lines)


def test_231v_v06_inventory_single_displacement_only_warns(tmp_path, monkeypatch):
    """Before: el inventario tiene una ancla unica en la linea 8.

    During: el candidato inserta texto sin ancla antes del fichero.
    After: el desplazamiento unico es aviso y no bloqueo.
    """
    registry = "productores:\n  - script_linea: 'herramienta/citada.py:8'\n    script_contiene: 'def ancla'\n"
    w = _non_ff_world(
        tmp_path,
        extra_base_files={
            "herramienta/citada.py": _citation_source(),
            ".agent/config/producer_registry.yaml": registry,
        },
        candidate_change=(
            "herramienta/citada.py",
            "arriba\n" + _citation_source(),
            f"{TICKET}: desplaza productor",
        ),
    )
    rc, lines = _citation_integrate(w, monkeypatch)
    assert rc == 0
    assert any(
        line.startswith("AVISO productor: cita desactualizada") for line in lines
    )


def test_231v_v07_new_entry_before_inherited_red_stays_a_warning(tmp_path, monkeypatch):
    """Before: una entrada heredada tiene un ancla ausente.

    During: el candidato inserta delante una entrada valida.
    After: la entrada vieja sigue siendo aviso y conserva su indice resultante.
    """
    old = "productores:\n  - script_linea: 'herramienta/citada.py:8'\n    script_contiene: 'no existe'\n"
    new = "productores:\n  - script_linea: 'herramienta/citada.py:1'\n    script_contiene: 'a1'\n  - script_linea: 'herramienta/citada.py:8'\n    script_contiene: 'no existe'\n"
    w = _non_ff_world(
        tmp_path,
        extra_base_files={
            "herramienta/citada.py": _citation_source(),
            ".agent/config/producer_registry.yaml": old,
        },
        candidate_change=(
            ".agent/config/producer_registry.yaml",
            new,
            f"{TICKET}: anade productor",
        ),
    )
    rc, lines = _citation_integrate(w, monkeypatch)
    assert rc == 0
    assert any(
        line.startswith("AVISO cita ya rota en HEAD: PRODUCTOR")
        and "productores[1]" in line
        for line in lines
    )
    assert not any(line.startswith("FAIL") for line in lines)


def test_231v_v08_universe_count_change_blocks_and_names_the_root(
    tmp_path, monkeypatch
):
    """Before: el recibo declara un fichero en la raiz herramienta.

    During: el candidato anade un segundo fichero versionado en esa raiz.
    After: rc 1 nombra el conteo y la salida de carpeta.
    """
    w = _non_ff_world(
        tmp_path,
        extra_base_files={"herramienta/citada.py": _citation_source()},
        candidate_change=(
            "herramienta/nueva.py",
            "x = 1\n",
            f"{TICKET}: anade fichero",
        ),
    )
    _add_alta_231v(w, monkeypatch, linea=8)
    rc, lines = _citation_integrate(w, monkeypatch)
    assert rc == 1
    assert lines[0].startswith("FAIL citas:")
    joined = "\n".join(lines)
    assert "raiz herramienta: 1 ficheros declarados, 2 en el arbol resultante" in joined
    assert "no cambiar los ficheros de esa carpeta" in joined


@pytest.mark.parametrize(
    "case",
    ["sin-origin", "arbol-no-creado", "conflicto"],
    ids=["sin-origin", "arbol-no-creado", "conflicto"],
)
def test_231v_v09_integrator_fails_closed(tmp_path, monkeypatch, case):
    """Before: el caso necesita una comprobacion de citas.

    During: se elimina origin/main o se simula un checkout ilegible/conflictivo.
    After: rc 2 salvo conflicto rc 1, sin mover HEAD ni dejar recibo.
    """
    w = _non_ff_world(
        tmp_path, extra_base_files={"herramienta/citada.py": _citation_source()}
    )
    _add_alta_231v(w, monkeypatch, linea=8)
    if case == "sin-origin":
        _git(w.destino, "update-ref", "-d", "refs/remotes/origin/main")
    elif case == "arbol-no-creado":
        monkeypatch.setattr(
            it,
            "_resultant_tree_checkout",
            lambda *args: (None, ["NO VERIFICABLE git worktree add de prueba"]),
        )
    else:
        monkeypatch.setattr(
            it,
            "_resultant_tree_checkout",
            lambda *args: (None, ["FAIL conflicto de prueba"]),
        )
    rc, lines = _citation_integrate(w, monkeypatch)
    assert rc == (1 if case == "conflicto" else 2)
    expected_first = {
        "sin-origin": "NO VERIFICABLE citas: origin/main",
        "arbol-no-creado": "NO VERIFICABLE git worktree add de prueba",
        "conflicto": "FAIL conflicto de prueba",
    }
    if case == "sin-origin":
        assert lines[0].startswith(expected_first[case])
    else:
        assert lines[0] == expected_first[case]
    assert _git(w.motor, "rev-parse", "HEAD") == w.base
    assert not it.receipt_path(w.destino, w.tip).exists()


def test_231v_v11_own_ticket_alta_is_not_exempt(tmp_path, monkeypatch):
    """Before: el ticket propio aun tiene una fila de backlog base.

    During: se elimina esa fila, se vuelve a dar de alta y se mueve su cita.
    After: el ticket propio bloquea como cualquier otra alta.
    """
    w = _non_ff_world(
        tmp_path,
        extra_base_files={"herramienta/citada.py": _citation_source()},
        candidate_change=(
            "herramienta/citada.py",
            "arriba\n" + _citation_source(),
            f"{TICKET}: mueve propia cita",
        ),
    )
    backlog = w.destino / ".agent" / "collaboration" / "backlog.md"
    backlog.write_text("", encoding="utf-8")
    _git(w.destino, "add", "--", ".agent/collaboration/backlog.md")
    _git(w.destino, "commit", "-q", "-m", "retira fila base")
    sha = _add_alta_231v(w, monkeypatch, ticket=TICKET, linea=8)
    rc, lines = _citation_integrate(w, monkeypatch)
    assert rc == 1
    assert lines[0].startswith("FAIL citas:")
    assert f"ALTA WOT-2026-999z (commit {sha[:12]})" in "\n".join(lines)


def test_231v_v12_red_citation_runs_no_focales(tmp_path, monkeypatch):
    """Before: el candidato rompera una cita de alta.

    During: se espia la puerta de focales despues de la puerta nueva.
    After: rc 1 y cero llamadas a focales.
    """
    w = _non_ff_world(
        tmp_path,
        extra_base_files={"herramienta/citada.py": _citation_source()},
        candidate_change=(
            "herramienta/citada.py",
            "arriba\n" + _citation_source(),
            f"{TICKET}: rompe cita",
        ),
    )
    _add_alta_231v(w, monkeypatch, linea=8)
    calls = []
    monkeypatch.setattr(
        it, "_ticket_window_focales_gate", lambda *args: calls.append(args) or (0, [])
    )
    rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)
    assert rc == 1
    assert lines[0].startswith("FAIL citas:")
    assert len(calls) == 0


@pytest.mark.parametrize("case", ["roto", "no-medible"], ids=["roto", "no-medible"])
def test_231v_v13_attest_warns_without_blocking(tmp_path, monkeypatch, case):
    """Before: attest debe medir el HEAD sin impedir el cierre.

    During: se deja una cita rota o se hace ilegible origin/main del destino.
    After: rc 0 conserva OK attest y anade el aviso correspondiente.
    """
    w = _non_ff_world(
        tmp_path,
        extra_base_files={"herramienta/citada.py": _citation_source()},
        candidate_change=(
            "herramienta/citada.py",
            "arriba\n" + _citation_source(),
            f"{TICKET}: mueve propia cita",
        ),
    )
    _add_alta_231v(w, monkeypatch, linea=3)
    _git(w.motor, "merge", "--ff-only", "candidate")
    if case == "no-medible":
        _git(w.destino, "update-ref", "-d", "refs/remotes/origin/main")
    rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor, attest=True)
    assert rc == 0
    assert lines[0].startswith("OK attest")
    if case == "roto":
        assert any(line.startswith("AVISO cita ya rota en HEAD") for line in lines)
    else:
        assert any(line.startswith("AVISO citas no medibles") for line in lines)


@pytest.mark.parametrize(
    "case",
    ["sin-nada", "verde", "rojo", "excepcion"],
    ids=["sin-nada", "verde", "rojo", "excepcion"],
)
def test_231v_v14_temporary_tree_is_only_built_when_needed_and_always_removed(
    tmp_path, monkeypatch, case
):
    """Before: el plan puede no necesitar arbol o puede juzgar verde/rojo.

    During: se espia la construccion y se fuerza una excepcion en el juicio.
    After: el arbol solo se crea cuando hace falta y siempre desaparece.
    """
    candidate_change = None
    if case in {"rojo", "excepcion"}:
        candidate_change = (
            "herramienta/citada.py",
            "arriba\n" + _citation_source(),
            f"{TICKET}: caso rojo",
        )
    w = _non_ff_world(
        tmp_path,
        extra_base_files={"herramienta/citada.py": _citation_source()},
        candidate_change=candidate_change,
    )
    if case != "sin-nada":
        _add_alta_231v(w, monkeypatch, linea=8)
    monkeypatch.setattr(it, "_ticket_window_focales_gate", lambda *args: (0, []))
    seen = []
    real_checkout = it._resultant_tree_checkout

    def spy_checkout(*args):
        result = real_checkout(*args)
        if result[0] is not None:
            seen.append(result[0])
        return result

    monkeypatch.setattr(it, "_resultant_tree_checkout", spy_checkout)
    if case == "excepcion":
        from scripts.flight import candidate_citations

        monkeypatch.setattr(
            candidate_citations,
            "judge",
            lambda *args: (_ for _ in ()).throw(RuntimeError("prueba")),
        )
        with pytest.raises(RuntimeError):
            it.integrate(TICKET, "candidate", w.destino, w.motor)
    else:
        rc, _lines = it.integrate(TICKET, "candidate", w.destino, w.motor)
        assert rc == (1 if case == "rojo" else 0)
        if case == "rojo":
            assert _lines[0].startswith("FAIL citas:")
    assert len(seen) == (0 if case == "sin-nada" else 1)
    assert all(not path.exists() for path in seen)
    assert _git(w.motor, "worktree", "list", "--porcelain").count("worktree ") == 2


def test_231v_v15_warnings_go_after_the_contract_line(tmp_path, monkeypatch):
    """Before: el inventario del motor ya tiene una cita rota.

    During: se ejecuta el wrapper como subproceso de integracion.
    After: la primera linea sigue siendo OK integrate y el aviso queda despues.
    """
    registry = "productores:\n  - ruta_o_patron: 'herramienta/citada.py'\n    script_linea: 'herramienta/citada.py:8'\n    script_contiene: 'no existe'\n"
    w = _non_ff_world(
        tmp_path,
        extra_base_files={
            "herramienta/citada.py": _citation_source(),
            ".agent/config/producer_registry.yaml": registry,
        },
    )
    salida = io.StringIO()
    with contextlib.redirect_stdout(salida):
        rc = it.main(
            [
                "--ticket",
                TICKET,
                "--candidate",
                "candidate",
                "--project-root",
                str(w.destino),
                "--motor-root",
                str(w.motor),
            ]
        )
    assert rc == 0
    output = salida.getvalue().splitlines()
    assert output[0].startswith("OK integrate")
    assert any(
        line.startswith("AVISO cita ya rota en HEAD: PRODUCTOR") for line in output[1:]
    )


def _family_case(
    tmp_path,
    lenses,
    reviewer="claude|claude-opus-5-6",
    author="codex|gpt-5.6-luna",
):
    tmp_path.mkdir(parents=True, exist_ok=True)
    world = _family_world(tmp_path, lenses)
    (world.destino / ".agent" / "collaboration" / f"FICHA_{TICKET}.md").write_text(
        f"autor_modelo: {author}\nrevisor_modelo: {reviewer}\n",
        encoding="utf-8",
    )
    return world


def test_200b_g12_check_family_modelos_claude_y_opus(tmp_path):
    cases = (
        (
            [("opencode", "nan/qwen4-35b-a3b"), ("claude", "claude-sonnet-5-6")],
            "claude|claude-sonnet-5-6",
            1,
        ),
        (
            [
                ("opencode", "nan/qwen4-35b-a3b"),
                ("anthropic_api", "claude-sonnet-5-5"),
            ],
            "anthropic_api|claude-sonnet-5-6",
            1,
        ),
        (
            [("opencode", "nan/qwen4-35b-a3b"), ("claude", "claude-opus-5-6")],
            "claude|claude-opus-5-6",
            1,
        ),
        (
            [("opencode", "nan/qwen4-35b-a3b"), ("claude", "opus")],
            "claude|claude-opus-5-6",
            1,
        ),
        (
            [("opencode", "nan/qwen4-35b-a3b"), ("claude", "claude-sonnet-5-6")],
            "claude|claude-opus-5-6",
            0,
        ),
    )
    for index, (lenses, reviewer, expected) in enumerate(cases):
        world = _family_case(tmp_path / str(index), lenses, reviewer)
        rc, lines = it.check_family(TICKET, "candidate", world.destino, world.motor)
        assert rc == expected, lines
        if expected:
            assert any("revisor" in line for line in lines)


def test_200b_g13_check_family_no_identificable_precede_verde(tmp_path):
    cases = (
        (
            [("claude", None), ("opencode", "nan/qwen4-35b-a3b")],
            "claude|claude-opus-5-6",
            2,
        ),
        (
            [
                ("claude", None),
                ("claude", "claude-opus-5-6"),
                ("opencode", "nan/qwen4-35b-a3b"),
            ],
            "claude|claude-opus-5-6",
            1,
        ),
        (
            [("claude", None), ("opencode", "nan/qwen4-35b-a3b")],
            "nan_api|deepseek-v4-flash",
            0,
        ),
        (
            [("claude", "claude-otra-9"), ("claude", "claude-sonnet-5-6")],
            "nan_api|deepseek-v4-flash",
            2,
        ),
    )
    for index, (lenses, reviewer, expected) in enumerate(cases):
        world = _family_case(tmp_path / str(index), lenses, reviewer)
        rc, _lines = it.check_family(TICKET, "candidate", world.destino, world.motor)
        assert rc == expected


def test_200b_g14_check_family_dos_deepseek_es_un_voto(tmp_path):
    duplicate = _family_case(
        tmp_path / "duplicate",
        [("nan_api", "deepseek-v4-flash"), ("opencode", "nan/deepseek-v4-flash")],
    )
    rc, lines = it.check_family(TICKET, "candidate", duplicate.destino, duplicate.motor)
    assert rc == 1 and any("un solo voto" in line for line in lines)
    distinct = _family_case(
        tmp_path / "distinct",
        [
            ("nan_api", "deepseek-v4-flash"),
            ("opencode", "nan/deepseek-v4-flash"),
            ("opencode", "nan/qwen4-35b-a3b"),
        ],
    )
    rc, _lines = it.check_family(TICKET, "candidate", distinct.destino, distinct.motor)
    assert rc == 0
    single = _family_case(
        tmp_path / "single",
        [("nan_api", "deepseek-v4-flash")],
    )
    rc, _lines = it.check_family(TICKET, "candidate", single.destino, single.motor)
    assert rc == 0


def test_200b_g15_check_family_laboratorio_externo_y_desconocido(tmp_path, monkeypatch):
    internal = _family_case(
        tmp_path / "internal",
        [("groq_api", "openai/gpt-oss-120b"), ("nan_api", "gemma4")],
        reviewer="gemini|gemini-3.8-flash-high",
    )
    rc, lines = it.check_family(TICKET, "candidate", internal.destino, internal.motor)
    assert rc == 1 and any("laboratorio" in line for line in lines)
    external = _family_case(
        tmp_path / "external",
        [("groq_api", "openai/gpt-oss-120b"), ("opencode", "nan/qwen4-35b-a3b")],
        reviewer="gemini|gemini-3.8-flash-high",
    )
    rc, _lines = it.check_family(TICKET, "candidate", external.destino, external.motor)
    assert rc == 0
    from scripts import ensemble_dispatch

    original = ensemble_dispatch.load_motor_config
    monkeypatch.setattr(
        ensemble_dispatch,
        "load_motor_config",
        lambda: {"ensemble_registry": {"backend_keys": {}}},
    )
    try:
        rc, lines = it.check_family(
            TICKET, "candidate", external.destino, external.motor
        )
    finally:
        monkeypatch.setattr(ensemble_dispatch, "load_motor_config", original)
    assert rc == 2 and any("laboratorio" in line for line in lines)


def test_200b_g16_panel_real_llega_a_check_family_y_a_integrate(tmp_path):
    document, _assignments = resolver.load_declaration(resolver.DEFAULT_AGENTS_JSON)
    document = panel_con_sonnet_200b(document)
    panel = resolver.resolve_panel_lentes_p34(
        document["asignaciones"],
        document["ensemble_registry"]["backend_keys"],
        "codex",
        "claude",
        autor_modelo="gpt-5.6-luna",
        revisor_modelo="claude-opus-5-6",
    )
    lenses = [
        (panel[key]["info"]["backend"], panel[key]["info"]["model"])
        for key in ("revision_1", "revision_2")
    ]
    assert lenses[0][1] == "nan/qwen4-35b-a3b"
    assert lenses[1][1] == "claude-sonnet-5-6"
    world = _family_case(tmp_path, lenses)
    _write_family_evidence(world.destino, world.tip, lenses)
    ficha_path = world.destino / ".agent" / "collaboration" / f"FICHA_{TICKET}.md"
    ficha_path.write_text(
        "autor_modelo: codex|gpt-5.6-luna\nrevisor_modelo: claude|claude-sonnet-5-6\n",
        encoding="utf-8",
    )
    rc, _lines = it.check_family(TICKET, "candidate", world.destino, world.motor)
    assert rc == 1
    ficha_path.write_text(
        "autor_modelo: codex|gpt-5.6-luna\nrevisor_modelo: claude|claude-opus-5-6\n",
        encoding="utf-8",
    )
    rc, lines = it.check_family(TICKET, "candidate", world.destino, world.motor)
    assert rc == 0, lines
    _write_default_gitleaks_config(world.motor)
    rc, lines = it.integrate(TICKET, "candidate", world.destino, world.motor)
    assert rc == 0, lines
    assert _git(world.cand, "rev-parse", "HEAD") == world.tip
    assert _git(world.motor, "rev-parse", "HEAD") == world.tip


def test_200b_g08_r1_sin_modelos_conserva_la_comparacion_por_familia():
    lenses = [
        {
            "backend_key": "SONNET",
            "backend": "claude",
            "model": "claude-sonnet-5-6",
            "family": "claude",
        },
        {
            "backend_key": "SIN_MODELO",
            "backend": "claude",
            "model": None,
            "family": "claude",
        },
        {
            "backend_key": "QWEN",
            "backend": "opencode",
            "model": "nan/qwen4-35b-a3b",
            "family": "qwen",
        },
    ]
    violations = it.family_violations("codex", "claude", lenses)
    assert len(violations) == 2
    assert any("SONNET" in line for line in violations)
    assert any("SIN_MODELO" in line for line in violations)
    assert not any("QWEN" in line for line in violations)
    assert it.family_unverifiable("codex", "claude", lenses) == []


def _545_set_tip(w: World, sha: str) -> None:
    """Before: a candidate tip changed; During: refresh family evidence; After: tip and evidence agree."""
    w.tip = sha
    _write_family_evidence(
        w.destino,
        sha,
        [("nan_api", "deepseek-v4-flash"), ("kilo", "nan/glm5.3-flash")],
    )


def _545_commit_document(
    repo: Path, relative: str, content: str, message: str | None = None
) -> str:
    """Before: ``relative`` is a document path; During: commit it with a ticket subject; After: return its SHA."""
    return _commit(repo, relative, content, message or f"{TICKET}: {relative}")


def _545_regenerate(repo: Path, message: str | None = None, amend: bool = False) -> str:
    """Before: the canon document is tracked; During: regenerate and commit all views; After: return the new tip."""
    from scripts.flight.check_pilares_views_fresh import generate_views_and_indices

    generate_views_and_indices(
        repo / it.PILARES_CANON_REL,
        repo / "prompts" / "vuelo_pilares_views",
        project_root=repo,
    )
    _git(repo, "add", "--", "prompts/vuelo_pilares_views")
    if amend:
        _git(repo, "commit", "-q", "--amend", "--no-edit")
    else:
        _git(repo, "commit", "-q", "-m", message or f"{TICKET}: regenera vistas")
    return _git(repo, "rev-parse", "HEAD")


def _619a_anchored(owner: str) -> str:
    """Before: receive the textual owner citation for one activity anchor.
    During: compose the split activity marker and its following procedure line.
    After: return an anchored activity document with the requested owner.
    """
    return (
        "<"
        + "!-- ACTIVIDAD: A-01 | uno | TIPIFICADA | dueno="
        + owner
        + " | programa=ninguno | control=ninguno | deuda=ninguna -->\n"
        + "pasos\n"
    )


def _545_freshness(repo: Path) -> int:
    """Before: ``repo`` has a canon or not; During: run the freshness checker; After: return only its rc."""
    from scripts.flight.check_pilares_views_fresh import run_pilares_views_fresh_check

    return run_pilares_views_fresh_check(project_root=repo)[0]


def _545_assert_rejection(
    w: World, rc: int, lines: list[str], head_before: str
) -> None:
    """Before: an integration was rejected; During: check the shared refusal contract; After: no state changed."""
    assert rc == 1, lines
    assert "vistas de pilares no frescas o ausentes" in lines[0]
    joined = "\n".join(lines)
    assert "no basta" in joined
    assert "rebasa" in joined
    assert "regenera" in joined
    assert _git(w.motor, "rev-parse", "HEAD") == head_before
    receipts = w.destino / it.RECEIPTS_REL
    assert not receipts.exists() or not any(receipts.glob("*.json"))
    assert _git(w.motor, "status", "--porcelain") == ""


def test_545_ff_rejects_document_without_regenerated_views(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before: the candidate adds an anchored activity document without new views.

    During: reject it, then regenerate on the candidate and integrate again.
    After: only the regenerated candidate runs focales and receives a receipt.
    """
    w = _world(tmp_path)
    _545_set_tip(
        w,
        _545_commit_document(w.cand, "docs/protocol/nuevo.md", _619a_anchored("aqui")),
    )
    focal_calls: list[object] = []
    real_focales = it.derive_and_run_ticket_focales

    def spy_focales(*args, **kwargs):
        focal_calls.append(None)
        return real_focales(*args, **kwargs)

    monkeypatch.setattr(it, "derive_and_run_ticket_focales", spy_focales)
    head_before = _git(w.motor, "rev-parse", "HEAD")
    rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)
    _545_assert_rejection(w, rc, lines, head_before)
    assert focal_calls == []

    _545_set_tip(w, _545_regenerate(w.cand))
    rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)
    assert rc == 0, lines
    assert _git(w.motor, "rev-parse", "HEAD") == w.tip
    assert it.receipt_path(w.destino, w.tip).is_file()
    assert len(list((w.destino / it.RECEIPTS_REL).glob("*.json"))) == 1
    assert _545_freshness(w.motor) == 0
    assert len(focal_calls) == 1


def test_545_cherry_pick_rejects_when_only_the_resultant_tree_is_stale(
    tmp_path: Path,
) -> None:
    """Before: the base has a cited one-line document and each branch is fresh on its own
    (the candidate cites that line; the flight adds another line with the same beginning).
    During: preview their cherry-pick result, where the cited text starts two lines.
    After: the resultant tree is rejected before focales or application.
    """
    w = _non_ff_world(
        tmp_path, extra_base_files={"docs/protocol/texto.md": "Texto citado\n"}
    )
    old_base = w.base
    base = _545_regenerate(w.motor, amend=True)
    _git(w.cand, "rebase", "-q", "--onto", base, old_base)
    w.base = base
    _545_commit_document(
        w.motor,
        "docs/protocol/texto.md",
        "Texto citado\nTexto citado otra vez\n",
        message="vuelo: documento",
    )
    _545_regenerate(w.motor, amend=True)
    _545_commit_document(
        w.cand,
        "docs/protocol/nuevo.md",
        _619a_anchored("docs/protocol/texto.md#Texto citado"),
    )
    _545_set_tip(w, _545_regenerate(w.cand, amend=True))
    assert _545_freshness(w.cand) == 0
    assert _545_freshness(w.motor) == 0
    head_before = _git(w.motor, "rev-parse", "HEAD")

    rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor, cherry_pick=True)
    _545_assert_rejection(w, rc, lines, head_before)


def test_545_cherry_pick_accepts_stale_tip_when_the_resultant_tree_is_fresh(
    tmp_path: Path,
) -> None:
    """Before: the candidate starts stale because the base has an anchored activity document.

    During: regenerate views only on the flight branch and preview the cherry-pick.
    After: the resultant tree stays fresh and integrates successfully.
    """
    w = _non_ff_world(
        tmp_path,
        extra_base_files={
            "docs/protocol/base.md": _619a_anchored("aqui"),
        },
        candidate_change=("src/c.py", "x = 3\n", f"{TICKET}: src change"),
    )
    _545_regenerate(w.motor, message="vuelo: regenera vistas")
    assert _545_freshness(w.cand) == 1
    assert _545_freshness(w.motor) == 0
    head_before = _git(w.motor, "rev-parse", "HEAD")

    rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor, cherry_pick=True)
    assert rc == 0, lines
    head_after = _git(w.motor, "rev-parse", "HEAD")
    assert head_after != head_before
    assert it.receipt_path(w.destino, head_after).is_file()
    assert len(list((w.destino / it.RECEIPTS_REL).glob("*.json"))) == 1
    assert _545_freshness(w.motor) == 0


def test_545_ff_accepts_document_outside_the_activity_universe(tmp_path: Path) -> None:
    """Before: the candidate adds a document outside the declared activity universe.

    During: integrate it through the resultant-tree gate without regeneration.
    After: the merge succeeds and the resulting views remain fresh.
    """
    w = _world(tmp_path)
    _545_set_tip(w, _545_commit_document(w.cand, "docs/otro.md", "# otro\n"))
    rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)
    assert rc == 0, lines
    assert _git(w.motor, "rev-parse", "HEAD") == w.tip
    assert it.receipt_path(w.destino, w.tip).is_file()
    assert len(list((w.destino / it.RECEIPTS_REL).glob("*.json"))) == 1
    assert _545_freshness(w.motor) == 0


@pytest.mark.parametrize("case", ["exito", "rechazo", "excepcion"])
def test_545_no_worktree_is_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Before: integration may succeed, reject stale views or become unverifiable.

    During: spy on the real resultant checkout and exercise the selected case.
    After: exactly one temporary checkout was removed and Git's worktree list is unchanged.
    """
    w = _world(tmp_path, stale_views=case == "rechazo")
    before = [
        line
        for line in _git(w.motor, "worktree", "list", "--porcelain").splitlines()
        if line.startswith("worktree ")
    ]
    seen: list[Path] = []
    real_checkout = it._resultant_tree_checkout

    def spy_checkout(*args):
        result = real_checkout(*args)
        if result[0] is not None:
            seen.append(result[0])
        return result

    monkeypatch.setattr(it, "_resultant_tree_checkout", spy_checkout)
    if case == "excepcion":
        from scripts.flight import check_pilares_views_fresh

        verify_calls: list[object] = []

        def fail_verify(*args, **kwargs):
            verify_calls.append(None)
            raise RuntimeError("prueba")

        monkeypatch.setattr(
            check_pilares_views_fresh, "verify_views_fresh", fail_verify
        )
        rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)
        assert rc == 2
        assert lines[0].startswith("NO VERIFICABLE")
        assert len(verify_calls) >= 1
        assert _git(w.motor, "rev-parse", "HEAD") == w.base
        assert not it.receipt_path(w.destino, w.tip).exists()
    else:
        rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)
        assert rc == (1 if case == "rechazo" else 0), lines
        if case == "exito":
            assert len(list((w.destino / it.RECEIPTS_REL).glob("*.json"))) == 1
    assert len(seen) == 1
    assert all(not path.exists() for path in seen)
    after = [
        line
        for line in _git(w.motor, "worktree", "list", "--porcelain").splitlines()
        if line.startswith("worktree ")
    ]
    assert after == before


def test_545_rejection_keeps_the_removal_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before: a resultant checkout will reject stale views.

    During: make its real removal return an additional warning.
    After: the view failure stays first and the removal warning is preserved.
    """
    w = _world(tmp_path, stale_views=True)
    real_remove = it._remove_resultant_tree

    def remove_with_warning(motor_root, tmp_path):
        real_remove(motor_root, tmp_path)
        return ["AVISO checkout temporal no retirado: juguete"]

    monkeypatch.setattr(it, "_remove_resultant_tree", remove_with_warning)
    rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)
    assert rc == 1
    assert "vistas de pilares no frescas o ausentes" in lines[0]
    assert "AVISO checkout temporal no retirado: juguete" in lines


@pytest.mark.parametrize("operation", ["borrado", "movido"])
def test_545_candidate_without_canon_is_rejected(
    tmp_path: Path, operation: str
) -> None:
    """Before: the candidate removes or moves the canon while the motor still has it.

    During: integrate through the resultant tree with canon_required enabled.
    After: the candidate is rejected without changing the motor.
    """
    w = _world(tmp_path)
    canon = str(it.PILARES_CANON_REL)
    if operation == "borrado":
        _git(w.cand, "rm", "-q", "--", canon)
        message = f"{TICKET}: borra canon"
    else:
        _git(w.cand, "mv", "--", canon, "docs/canon_movido.md")
        message = f"{TICKET}: mueve canon"
    _git(w.cand, "commit", "-q", "-m", message)
    _545_set_tip(w, _git(w.cand, "rev-parse", "HEAD"))
    head_before = _git(w.motor, "rev-parse", "HEAD")

    rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)
    _545_assert_rejection(w, rc, lines, head_before)


def test_545_gate_without_canon_on_both_sides_is_green(tmp_path: Path) -> None:
    """Before: a toy repository has no canon and has an empty producer registry.

    During: run the focales gate directly on a real candidate worktree.
    After: the optional canon is skipped and the repository HEAD is untouched.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "core.autocrlf", "false")
    _git(repo, "config", "user.email", "t@e.com")
    _git(repo, "config", "user.name", "T")
    _commit(repo, "README.md", "# toy\n", "init")
    _commit(
        repo,
        ".agent/config/producer_registry.yaml",
        "productores: []\n",
        "registry vacio",
    )
    cand = tmp_path / "cand"
    _git(repo, "worktree", "add", "-q", "-b", "candidate", str(cand))
    candidate_sha = _545_commit_document(cand, "src/a.py", "x = 1\n")
    head = _git(repo, "rev-parse", "HEAD")

    rc, lines = it._ticket_window_focales_gate(
        repo, "integrate", head, candidate_sha, None
    )
    assert rc == 0, lines
    assert _git(repo, "rev-parse", "HEAD") == head


def test_545_attest_and_check_family_skip_the_views(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before: the motor has stale views but valid family evidence.

    During: run check-family, normal integration and then attest while counting freshness checks.
    After: only normal integration checks views; check-family and attest do not.
    """
    w = _world(tmp_path, stale_views=True)
    from scripts.flight import check_pilares_views_fresh

    real_verify = check_pilares_views_fresh.verify_views_fresh
    verify_calls: list[object] = []

    def spy_verify(*args, **kwargs):
        verify_calls.append(None)
        return real_verify(*args, **kwargs)

    monkeypatch.setattr(check_pilares_views_fresh, "verify_views_fresh", spy_verify)
    rc = it.main(
        [
            "--ticket",
            TICKET,
            "--candidate",
            "candidate",
            "--project-root",
            str(w.destino),
            "--motor-root",
            str(w.motor),
            "--check-family",
        ]
    )
    assert rc == 0
    assert verify_calls == []

    rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)
    assert rc == 1, lines
    assert len(verify_calls) >= 1
    calls_after_integrate = len(verify_calls)

    _git(w.motor, "merge", "--ff-only", "candidate")
    rc, lines = it.integrate(TICKET, w.tip, w.destino, w.motor, attest=True)
    assert rc == 0, lines
    assert len(verify_calls) == calls_after_integrate


@contextlib.contextmanager
def _440g_titular(
    motor: Path,
    pase: tuple[str, str, str, str] | None = None,
    borrar: bool = False,
):
    """Before: motor es un repositorio aislado y pase puede ser valido.
    During: un proceso real sostiene CerrojoCola y espera stdin.
    After: el proceso termina y se espera antes de devolver.
    """
    code = (
        "import sys\n"
        "from pathlib import Path\n"
        "from scripts.flight.cola_pytest import CerrojoCola\n"
        "with CerrojoCola(Path(sys.argv[1])) as lock:\n"
        "    if len(sys.argv) > 2:\n"
        "        token, entry, ticket, commit = sys.argv[2].split('|')\n"
        "        lock.escribe_pase(token, entry, ticket, commit)\n"
        "        if len(sys.argv) > 3:\n"
        "            lock.borra_pase()\n"
        "    print('LISTO', flush=True)\n"
        "    sys.stdin.read()\n"
    )
    command = [sys.executable, "-c", code, str(motor)]
    if pase is not None:
        command.append("|".join(pase))
        if borrar:
            command.append("borrar")
    process = subprocess.Popen(
        command,
        cwd=_MOTOR_ROOT,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert process.stdout is not None
        assert process.stdout.readline().strip() == "LISTO"
        yield process
    finally:
        if process.stdin is not None:
            process.stdin.close()
        if process.poll() is None:
            process.kill()
        process.wait(timeout=10)


@pytest.fixture(autouse=True)
def _440g_clear_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    """Before: a prior case may leave queue variables in the process.
    During: remove both variables before the integration case.
    After: no pass crosses a test boundary.
    """
    monkeypatch.delenv("COLA_PYTEST_PASE", raising=False)
    monkeypatch.delenv("COLA_PYTEST_FLIGHT_DIR", raising=False)


def _440g_rejected(world: World, head: str, lines: list[str]) -> None:
    """Before: integrate returned a queue refusal.
    During: check the stable public evidence.
    After: rc, first line, HEAD and receipts prove no integration occurred.
    """
    assert (
        lines[0]
        == "NO VERIFICABLE cola de pytest viva: apunta la entrega o pausa la cola"
    )
    assert _git(world.motor, "rev-parse", "HEAD") == head
    assert not it.receipt_path(world.destino, world.tip).exists()


@pytest.mark.parametrize(
    "case", ["sin-pase", "pase-falso", "otro-ticket", "otro-commit"]
)
def test_440g_q18_live_queue_blocks_manual_integration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Before: a real queue holder publishes no usable authorization for this call.
    During: call integrate through its public API for each refusal form.
    After: rc 2, exact first line, unchanged HEAD and no receipt are observed.
    """
    world_root = tmp_path / case
    world_root.mkdir()
    world = _world(world_root)
    authorization = "auth-440g"
    payload = (authorization, "0001-WOT-2026-440g", TICKET, world.tip)
    if case == "otro-ticket":
        payload = (authorization, payload[1], "WOT-2026-440-other", payload[3])
        monkeypatch.setenv("COLA_PYTEST_PASE", authorization)
    elif case == "otro-commit":
        payload = (authorization, payload[1], payload[2], "0" * 40)
        monkeypatch.setenv("COLA_PYTEST_PASE", authorization)
    elif case == "pase-falso":
        monkeypatch.setenv("COLA_PYTEST_PASE", "token-falso")
    head = _git(world.motor, "rev-parse", "HEAD")
    with _440g_titular(world.motor, payload):
        rc, lines = it.integrate(TICKET, "candidate", world.destino, world.motor)
    assert rc == 2
    _440g_rejected(world, head, lines)


def test_440g_q18_used_pass_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before: the holder writes and revokes the exact pass before integration.
    During: use the revoked token through integrate.
    After: the live queue is still fail-closed and no receipt is written.
    """
    world = _world(tmp_path)
    authorization = "auth-used"
    monkeypatch.setenv("COLA_PYTEST_PASE", authorization)
    head = _git(world.motor, "rev-parse", "HEAD")
    with _440g_titular(
        world.motor,
        (authorization, "0001-WOT-2026-440g", TICKET, world.tip),
        borrar=True,
    ):
        rc, lines = it.integrate(TICKET, "candidate", world.destino, world.motor)
    assert rc == 2
    _440g_rejected(world, head, lines)


def test_440g_q18_queue_starting_during_the_focales_blocks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before: no queue exists at the first look.
    During: focales starts a real holder before the second look.
    After: the second queue check rejects before applying the candidate.
    """
    world = _world(tmp_path)
    holder: Any = None

    def gate(*_args: Any, **_kwargs: Any) -> tuple[int, list[str]]:
        nonlocal holder
        holder = _440g_titular(world.motor)
        holder.__enter__()
        return 0, ["OK 0 focales derivados"]

    monkeypatch.setattr(it, "_ticket_window_focales_gate", gate)
    head = _git(world.motor, "rev-parse", "HEAD")
    try:
        rc, lines = it.integrate(TICKET, "candidate", world.destino, world.motor)
    finally:
        if holder is not None:
            holder.__exit__(None, None, None)
    assert rc == 2
    _440g_rejected(world, head, lines)


def test_440g_q18_current_pass_goes_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before: the live holder publishes the exact ticket and commit pass.
    During: integrate uses the pass at both queue looks.
    After: rc 0 advances HEAD and writes the receipt.
    """
    world = _world(tmp_path)
    authorization = "auth-current"
    monkeypatch.setenv("COLA_PYTEST_PASE", authorization)
    with _440g_titular(
        world.motor, (authorization, "0001-WOT-2026-440g", TICKET, world.tip)
    ):
        rc, lines = it.integrate(TICKET, "candidate", world.destino, world.motor)
    assert rc == 0, lines
    assert _git(world.motor, "rev-parse", "HEAD") == world.tip
    assert it.receipt_path(world.destino, world.tip).is_file()


@pytest.mark.parametrize("stale_file", [False, True])
def test_440g_q18_without_a_live_queue_nothing_changes(
    tmp_path: Path, stale_file: bool
) -> None:
    """Before: the queue is absent or only an unlocked stale file exists.
    During: integrate through the normal API.
    After: both forms proceed and the stale file is not mistaken for a holder.
    """
    world_root = tmp_path / str(stale_file)
    world_root.mkdir()
    world = _world(world_root)
    from scripts.flight import cola_pytest as cola

    path = (
        cola._runner_paths(world.motor).cross_worktree_lock.parent / "cola_pytest.lock"
    )
    if stale_file:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"\0" + json.dumps({"pid": os.getpid(), "pase": "x"}).encode())
    rc, lines = it.integrate(TICKET, "candidate", world.destino, world.motor)
    assert rc == 0, lines
    assert _git(world.motor, "rev-parse", "HEAD") == world.tip
    if stale_file:
        assert path.is_file()
    else:
        assert not path.exists()


def test_440g_q18_attest_does_not_look(tmp_path: Path) -> None:
    """Before: a live queue exists and the candidate is already integrated.
    During: attest the integrated tip.
    After: attest succeeds without consulting the queue.
    """
    world = _world(tmp_path)
    _git(world.motor, "merge", "--ff-only", "candidate")
    with _440g_titular(world.motor):
        rc, lines = it.integrate(
            TICKET, world.tip, world.destino, world.motor, attest=True
        )
    assert rc == 0, lines


def test_440g_q18_unreadable_lock_is_rc2(tmp_path: Path) -> None:
    """Before: the shared lock path is a directory, not a lock file.
    During: integrate asks the queue guard to inspect it.
    After: the guard returns rc 2 and leaves HEAD unchanged.
    """
    world = _world(tmp_path)
    from scripts.flight import cola_pytest as cola

    path = (
        cola._runner_paths(world.motor).cross_worktree_lock.parent / "cola_pytest.lock"
    )
    path.mkdir(parents=True, exist_ok=True)
    head = _git(world.motor, "rev-parse", "HEAD")
    rc, lines = it.integrate(TICKET, "candidate", world.destino, world.motor)
    assert rc == 2
    assert lines[0].startswith("NO VERIFICABLE")
    assert _git(world.motor, "rev-parse", "HEAD") == head
    assert not list((world.destino / it.RECEIPTS_REL).glob("*.json"))


def test_440g_q18_focales_do_not_inherit_the_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before: the live holder has a valid pass for the ticket.
    During: replace focal execution and inspect only its supplied environment.
    After: the focal environment has no queue pass and integration succeeds.
    """
    world = _world(tmp_path)
    authorization = "auth-focal"
    monkeypatch.setenv("COLA_PYTEST_PASE", authorization)
    seen: list[bool] = []

    def fake_focales(*_args: Any, **kwargs: Any) -> dict[str, str]:
        seen.append("COLA_PYTEST_PASE" in kwargs["env"])
        return {"status": "empty"}

    monkeypatch.setattr(it, "derive_and_run_ticket_focales", fake_focales)
    with _440g_titular(
        world.motor, (authorization, "0001-WOT-2026-440g", TICKET, world.tip)
    ):
        rc, lines = it.integrate(TICKET, "candidate", world.destino, world.motor)
    assert rc == 0, lines
    assert seen == [False]


@pytest.mark.parametrize("cherry", [False, True])
def test_440g_q22_commit_after_the_second_look(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cherry: bool
) -> None:
    """Before: the gate starts with a stable clean HEAD.
    During: commit an unrelated file immediately after the second look.
    After: integration refuses before applying the candidate and writes no receipt.
    """
    world = _non_ff_world(tmp_path) if cherry else _world(tmp_path)
    original = it._motor_changed_during_gate
    foreign_heads: list[str] = []

    def wrapped(*args: Any, **kwargs: Any) -> str | None:
        result = original(*args, **kwargs)
        foreign_heads.append(_commit(world.motor, "ajeno.txt", "ajeno\n", "unrelated"))
        return result

    monkeypatch.setattr(it, "_motor_changed_during_gate", wrapped)
    rc, lines = it.integrate(
        TICKET, "candidate", world.destino, world.motor, cherry_pick=cherry
    )
    assert rc == 2
    assert lines[0].startswith("NO VERIFICABLE el HEAD del motor cambio")
    assert foreign_heads
    assert _git(world.motor, "rev-parse", "HEAD") == foreign_heads[0]
    assert not list((world.destino / it.RECEIPTS_REL).glob("*.json"))


@pytest.mark.parametrize("cherry", [False, True])
def test_440g_q22_commit_between_reread_and_apply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cherry: bool
) -> None:
    """Before: the second look is clean.
    During: an unrelated commit lands just before merge or cherry-pick.
    After: ff reports HEAD movement and cherry-pick reports foreign commits.
    """
    world = _non_ff_world(tmp_path) if cherry else _world(tmp_path)
    original = it._git
    inserted = False
    foreign_heads: list[str] = []

    def wrapped(repo: Path, *args: str) -> tuple[int, str]:
        nonlocal inserted
        operation = args[0] if args else ""
        if (
            not inserted
            and repo.resolve() == world.motor.resolve()
            and operation in {"merge" if not cherry else "cherry-pick"}
        ):
            inserted = True
            foreign_heads.append(
                _commit(world.motor, "ajeno.txt", "ajeno\n", "unrelated")
            )
        return original(repo, *args)

    monkeypatch.setattr(it, "_git", wrapped)
    rc, lines = it.integrate(
        TICKET, "candidate", world.destino, world.motor, cherry_pick=cherry
    )
    assert rc == 2
    if cherry:
        assert lines[0] == "NO VERIFICABLE commits ajenos en M durante la integracion"
        assert (world.motor / "ajeno.txt").is_file()
    else:
        assert lines[0].startswith("NO VERIFICABLE el HEAD del motor cambio")
    assert foreign_heads
    current = _git(world.motor, "rev-parse", "HEAD")
    if cherry:
        assert (
            _git(world.motor, "merge-base", "--is-ancestor", foreign_heads[0], current)
            == ""
        )
    else:
        assert current == foreign_heads[0]
    assert not list((world.destino / it.RECEIPTS_REL).glob("*.json"))


def _201e_local_identity(repo: Path, key: str, value: str) -> None:
    """Before: repo is a toy repository.
    During: write one local identity value with Git scoped by -C.
    After: the toy repository has exactly that local value.
    """
    result = subprocess.run(
        ["git", "-C", str(repo), "config", "--local", key, value],
        capture_output=True,
        text=True,
        env=_git_env_without_repo_identity(),
        check=False,
    )
    assert result.returncode == 0, result.stderr


def _201e_commit_identity(
    repo: Path,
    rel: str,
    content: str,
    message: str,
    *,
    author: tuple[str, str] = ("T", "t@e.com"),
    committer: tuple[str, str] | None = None,
) -> str:
    """Before: repo is a candidate toy with a local identity.
    During: commit one ticket file with explicit author and committer variables.
    After: return the new candidate tip.
    """
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    env = _git_env_without_repo_identity()
    commit_identity = committer or author
    env.update(
        {
            "GIT_AUTHOR_NAME": author[0],
            "GIT_AUTHOR_EMAIL": author[1],
            "GIT_COMMITTER_NAME": commit_identity[0],
            "GIT_COMMITTER_EMAIL": commit_identity[1],
        }
    )
    add_result = subprocess.run(
        ["git", "-C", str(repo), "add", "--", rel],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert add_result.returncode == 0, add_result.stderr
    result = subprocess.run(
        ["git", "-C", str(repo), "commit", "-q", "-m", message],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    head_result = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert head_result.returncode == 0, head_result.stderr
    return head_result.stdout.strip()


def _201e_world(tmp_path: Path, cherry: bool) -> World:
    """Before: tmp_path is empty.
    During: build the requested real integration world with a motor marker.
    After: return a world whose base and candidate have usable evidence.
    """
    if cherry:
        return _non_ff_world(
            tmp_path,
            flight_change=("flight.txt", "flight\n", f"{TICKET}: flight"),
            extra_base_files={"MANIFEST.distribute": "x\n"},
        )
    return _world(tmp_path, extra_base_files={"MANIFEST.distribute": "x\n"})


def _201e_append_foreign_then_good(w: World, role: str) -> tuple[str, str]:
    """Before: w has a good candidate window.
    During: append one foreign commit in the selected role and one good tip commit.
    After: refresh evidence and return both SHAs.
    """
    foreign = ("Bad", "bad@example.invalid")
    if role == "autor":
        bad = _201e_commit_identity(
            w.cand,
            "src/foreign.txt",
            "bad\n",
            f"{TICKET}: foreign",
            author=foreign,
            committer=("T", "t@e.com"),
        )
    else:
        bad = _201e_commit_identity(
            w.cand,
            "src/foreign.txt",
            "bad\n",
            f"{TICKET}: foreign",
            author=("T", "t@e.com"),
            committer=foreign,
        )
    good = _201e_commit_identity(
        w.cand, "src/good-after.txt", "good\n", f"{TICKET}: good after"
    )
    _545_set_tip(w, good)
    return bad, good


def _201e_rejected(w: World, head: str, rc: int, lines: list[str], first: str) -> None:
    """Before: integration was expected to reject.
    During: inspect its public refusal and persistent state.
    After: rc, HEAD, and receipts prove that no integration occurred.
    """
    assert rc == 1, lines
    assert lines[0].startswith(first)
    assert _git(w.motor, "rev-parse", "HEAD") == head
    receipts = w.destino / it.RECEIPTS_REL
    assert not receipts.exists() or not list(receipts.glob("*.json"))


def _201e_named_shas(lines: list[str]) -> set[str]:
    """Before: lines contains the public refusal followed by diagnostics.
    During: take the token before the first colon from each diagnostic line.
    After: return exactly the short SHAs named by the refusal.
    """
    return {line.strip().partition(":")[0] for line in lines[1:] if ":" in line}


@pytest.mark.parametrize("role", ["autor", "confirmador"])
@pytest.mark.parametrize("cherry", [False, True])
def test_201e_i06_integrador_rechaza_identidad_ajena(
    tmp_path: Path, role: str, cherry: bool
) -> None:
    """Before: the candidate window has one foreign author or committer.
    During: integrate through the real direct or cherry-pick world.
    After: the foreign SHA is the only window identity named and HEAD is unchanged.
    """
    w = _201e_world(tmp_path, cherry)
    bad, _ = _201e_append_foreign_then_good(w, role)
    head = _git(w.motor, "rev-parse", "HEAD")
    rc, lines = it.integrate(
        TICKET,
        "candidate",
        w.destino,
        w.motor,
        cherry_pick=cherry,
    )
    _201e_rejected(w, head, rc, lines, "FAIL commits con una identidad")
    assert _201e_named_shas(lines) == {_git(w.motor, "rev-parse", "--short", bad)}


@pytest.mark.parametrize("cherry", [False, True])
def test_201e_i07_la_ventana_no_fija_la_referencia(
    tmp_path: Path, cherry: bool
) -> None:
    """Before: the base has a fixed good identity and the window gets many bad commits.
    During: integrate after adding two more bad commits than the base commit count.
    After: every bad SHA is named while the good base commits are not.
    """
    w = _201e_world(tmp_path, cherry)
    count = int(_git(w.motor, "rev-list", "--count", w.base))
    bad_shas = [
        _201e_commit_identity(
            w.cand,
            f"src/bad-{index}.txt",
            f"bad {index}\n",
            f"{TICKET}: bad {index}",
            author=("Bad", "bad@example.invalid"),
            committer=("Bad", "bad@example.invalid"),
        )
        for index in range(count + 2)
    ]
    _545_set_tip(w, bad_shas[-1])
    head = _git(w.motor, "rev-parse", "HEAD")
    rc, lines = it.integrate(
        TICKET, "candidate", w.destino, w.motor, cherry_pick=cherry
    )
    _201e_rejected(w, head, rc, lines, "FAIL commits con una identidad")
    assert _201e_named_shas(lines) == {
        _git(w.motor, "rev-parse", "--short", sha) for sha in bad_shas
    }


def test_201e_i07_la_referencia_sale_del_merge_base(tmp_path: Path) -> None:
    """Before: the motor diverges with an extra identity after the merge-base.
    During: integrate a good cherry-pick candidate whose window is based at that merge-base.
    After: the candidate advances HEAD and leaves its receipt.
    """
    w = _non_ff_world(
        tmp_path,
        flight_change=("flight.txt", "flight\n", f"{TICKET}: flight"),
    )
    motor_head = _git(w.motor, "rev-parse", "HEAD")
    merge_base = _git(w.motor, "merge-base", motor_head, "candidate")
    count = int(_git(w.motor, "rev-list", "--count", merge_base))
    for index in range(count + 2):
        _201e_commit_identity(
            w.motor,
            f"foreign-flight-{index}.txt",
            f"foreign {index}\n",
            f"foreign flight {index}",
            author=("Other", "other@example.invalid"),
            committer=("Other", "other@example.invalid"),
        )
    head = _git(w.motor, "rev-parse", "HEAD")
    rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor, cherry_pick=True)
    assert rc == 0, lines
    new_head = _git(w.motor, "rev-parse", "HEAD")
    assert new_head != head
    assert it.receipt_path(w.destino, new_head).is_file()


@pytest.mark.parametrize("case", ["autor", "local"])
def test_201e_i08_se_rechaza_antes_de_la_puerta(
    tmp_path: Path, monkeypatch, case: str
) -> None:
    """Before: either the window or the motor local identity is foreign.
    During: spy on the focales gate while integrating the real world.
    After: identity refusal happens before focales and leaves no state change.
    """
    w = _201e_world(tmp_path, cherry=False)
    if case == "autor":
        _201e_append_foreign_then_good(w, "autor")
    else:
        _201e_local_identity(w.motor, "user.email", "a@b")
    calls: list[tuple[object, ...]] = []

    def focales(*args: object) -> tuple[int, list[str]]:
        calls.append(args)
        return 0, ["OK 0 focales derivados"]

    monkeypatch.setattr(it, "_ticket_window_focales_gate", focales)
    head = _git(w.motor, "rev-parse", "HEAD")
    rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)
    first = (
        "FAIL commits con una identidad"
        if case == "autor"
        else "FAIL identidad de git del motor"
    )
    _201e_rejected(w, head, rc, lines, first)
    assert calls == []


@pytest.mark.parametrize("cherry", [False, True])
def test_201e_i09_se_vuelve_a_mirar_antes_de_aplicar(
    tmp_path: Path, monkeypatch, cherry: bool
) -> None:
    """Before: the real world starts with good identity and evidence.
    During: change the motor email inside the focales gate.
    After: the second identity check rejects before merge or cherry-pick.
    """
    w = _201e_world(tmp_path, cherry)
    calls: list[tuple[object, ...]] = []

    def focales(*args: object) -> tuple[int, list[str]]:
        calls.append(args)
        _201e_local_identity(w.motor, "user.email", "a@b")
        return 0, ["OK 0 focales derivados"]

    monkeypatch.setattr(it, "_ticket_window_focales_gate", focales)
    head = _git(w.motor, "rev-parse", "HEAD")
    rc, lines = it.integrate(
        TICKET, "candidate", w.destino, w.motor, cherry_pick=cherry
    )
    _201e_rejected(w, head, rc, lines, "FAIL identidad de git del motor")
    assert len(calls) == 1
    assert lines[0].startswith("FAIL identidad de git del motor")


def test_201e_i04_ventana_ilegible_se_rechaza(tmp_path: Path) -> None:
    """Before: the motor HEAD is real but the supplied integration base is not.
    During: call _finish with an unreadable base SHA.
    After: rc 2, no application, and no receipt are returned.
    """
    w = _201e_world(tmp_path, cherry=False)
    head = _git(w.motor, "rev-parse", "HEAD")
    rc, lines = it._finish(
        TICKET, w.tip, "integrate", w.destino, w.motor, head, None, "0" * 40
    )
    assert rc == 2
    assert lines[0].startswith("NO VERIFICABLE identidad")
    assert _git(w.motor, "rev-parse", "HEAD") == head
    receipts = w.destino / it.RECEIPTS_REL
    assert not list(receipts.glob("*.json"))


def test_201e_i10_attest_no_mira_identidades(tmp_path: Path, monkeypatch) -> None:
    """Before: a foreign-identity candidate is integrated manually with ff-only.
    During: attest it while spying on all identity helpers.
    After: attest succeeds, writes a receipt, and calls none of those helpers.
    """
    w = _201e_world(tmp_path, cherry=False)
    _201e_commit_identity(
        w.cand,
        "src/foreign.txt",
        "bad\n",
        f"{TICKET}: foreign",
        author=("Bad", "bad@example.invalid"),
        committer=("Bad", "bad@example.invalid"),
    )
    foreign_tip = _git(w.cand, "rev-parse", "HEAD")
    _545_set_tip(w, foreign_tip)
    _git(w.motor, "merge", "--ff-only", "candidate")
    from scripts import check_commit_worktree as ccw

    calls: list[str] = []
    for name in ("check_local_identity", "foreign_identities", "reference_identity"):
        original = getattr(ccw, name)

        def spy(*args: object, _name=name, _original=original, **kwargs: object):
            calls.append(_name)
            return _original(*args, **kwargs)

        monkeypatch.setattr(ccw, name, spy)
    rc, lines = it.integrate(TICKET, w.tip, w.destino, w.motor, attest=True)
    assert rc == 0, lines
    assert lines[0].startswith("OK attest")
    assert it.receipt_path(w.destino, w.tip).is_file()
    assert calls == []


_570_GUARD = ("scripts/check_example.py", "scripts/prepush_check.py")


def _570_commit(repo: Path, ficheros: tuple[str, ...], mensaje: str) -> str:
    """Before: `repo` es un repositorio git y `ficheros` son rutas nuevas.
    During: escribe las rutas, las anade juntas y crea un unico commit.
    After: devuelve el SHA del commit creado con el mensaje recibido.
    """
    for fichero in ficheros:
        path = repo / fichero
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"contenido 570 {mensaje}\n", encoding="utf-8")
    _git(repo, "add", "--", *ficheros)
    _git(repo, "commit", "-q", "-m", mensaje)
    return _git(repo, "rev-parse", "HEAD")


def _570_world(
    tmp_path: Path,
    cherry: bool,
    ficheros: tuple[str, ...],
    mensaje: str,
    ajeno: bool = False,
) -> World:
    """Before: se necesita una ventana sintetica de integracion 570.
    During: prepara `_world`, opcionalmente adelanta el motor y crea el commit del ticket.
    After: devuelve un mundo cuyo tip es el commit nuevo y cuya evidencia esta actualizada.
    """
    w = _world(tmp_path)
    if ajeno:
        _570_commit(w.motor, _570_GUARD, "cambio ajeno sin marca")
        motor_head = _git(w.motor, "rev-parse", "HEAD")
        _git(w.cand, "reset", "-q", "--hard", motor_head)
    tip = _570_commit(w.cand, ficheros, mensaje)
    _545_set_tip(w, tip)
    if cherry:
        _570_commit(w.motor, ("flight.txt",), "avanza el vuelo")
    return w


def _570_recibos(w: World) -> list[Path]:
    """Before: `w` contiene el destino de una integracion sintetica.
    During: enumera los recibos JSON bajo la ruta contractual del destino.
    After: devuelve la lista ordenada de recibos encontrados.
    """
    return sorted((w.destino / it.RECEIPTS_REL).glob("*.json"))


def _570_parado(
    caso: str,
    w: World,
    head: str,
    rc: int,
    lines: list[str],
    esperado: int,
    primera: str,
) -> None:
    """Before: una integracion 570 ha terminado sin mutar el motor.
    During: verifica rc, contrato inicial, HEAD intacto y ausencia de recibos.
    After: todas las invariantes fail-closed quedan comprobadas con mensajes del caso.
    """
    assert rc == esperado, f"{caso} rc={rc} lines={lines!r}"
    assert lines[0].startswith(primera), f"{caso} primera={lines[0]!r}"
    actual_head = _git(w.motor, "rev-parse", "HEAD")
    assert actual_head == head, f"{caso} head={actual_head} esperado={head}"
    recibos = _570_recibos(w)
    assert not recibos, f"{caso} recibos={recibos!r}"


def _570_integrado(caso: str, w: World, head: str, rc: int, lines: list[str]) -> None:
    """Before: una integracion 570 debe haber superado todos los gates.
    During: comprueba avance del motor y que el recibo apunta al HEAD integrado.
    After: queda validado el unico recibo producido por la operacion.
    """
    assert rc == 0, f"{caso} rc={rc} lines={lines!r}"
    nuevo = _git(w.motor, "rev-parse", "HEAD")
    assert nuevo != head, f"{caso} head={nuevo} previo={head}"
    if _git(w.motor, "merge-base", head, w.tip) == head:
        assert nuevo == w.tip, f"{caso} head={nuevo} esperado={w.tip}"
    recibos = _570_recibos(w)
    esperado = [it.receipt_path(w.destino, nuevo)]
    assert recibos == esperado, f"{caso} recibos={recibos!r} esperado={esperado!r}"


def _570_capture_runner(original: Any, seen: list[list[str]]) -> Any:
    """Before: `original` es el runner real y `seen` esta vacia.
    During: devuelve un wrapper que copia los argv de cada ejecucion.
    After: el wrapper delega sin alterar el resultado del runner original.
    """
    return lambda *args, **kwargs: (
        (seen.append(list(args[0])) if "--range" in args[0] else None)
        or original(*args, **kwargs)
    )


def _570_variant_runner(original: Any, variant: str) -> Any:
    """Before: `variant` describe el fallo sintetico del verificador.
    During: crea un runner que solo altera la orden que contiene `--range`.
    After: devuelve resultados reproducibles para cada camino fail-closed.
    """

    def _570_runner(*args: Any, **kwargs: Any) -> Any:
        """Before: recibe una orden del subprocess capturado.
        During: altera solo el resultado de la orden del gate solicitada.
        After: devuelve el resultado sintetico o delega en el runner original.
        """
        argv = list(args[0])
        if "--range" not in argv:
            return original(*args, **kwargs)
        if variant == "oserror":
            raise OSError("no arranca")
        if variant == "traceback":
            return subprocess.CompletedProcess(
                argv, 1, "", "Traceback (most recent call last):\nboom"
            )
        if variant == "operativo":
            return subprocess.CompletedProcess(
                argv, 1, "FAIL: git rev-list 'x': fatal", ""
            )
        return subprocess.CompletedProcess(argv, 2, f"FAIL: {'a' * 40}: algo", "")

    return _570_runner


@pytest.mark.parametrize("cherry_pick", [False, True], ids=["ff", "cp"])
def test_570_d01_sin_marca_se_para(tmp_path: Path, cherry_pick: bool) -> None:
    """Before: la ventana toca guard y gate sin marca de desbloqueo.
    During: intenta integrar en avance directo o cherry-pick.
    After: la integracion queda bloqueada por el finding no clasificado.
    """
    caso = f"d-01 {'cp' if cherry_pick else 'ff'}:"
    w = _570_world(tmp_path, cherry_pick, _570_GUARD, f"{TICKET}: retoque")
    head = _git(w.motor, "rev-parse", "HEAD")
    rc, lines = it.integrate(
        TICKET, "candidate", w.destino, w.motor, cherry_pick=cherry_pick
    )
    _570_parado(
        caso, w, head, rc, lines, 1, f"FAIL unblock-trace {TICKET}: 1 finding(s) en "
    )
    hallazgo = f"FAIL: {w.tip}: unclassified corrected non-declarative candidate"
    assert hallazgo in lines, f"{caso} hallazgo={hallazgo!r} lines={lines!r}"


def test_570_c01_antes_que_la_familia(tmp_path: Path, monkeypatch) -> None:
    """Before: la traza debe evaluarse antes del gate de familia.
    During: sustituye `check_family` por un doble que registra si fue llamado.
    After: el finding bloquea y la familia no llega a ejecutarse.
    """
    calls: list[tuple[Any, ...]] = []
    monkeypatch.setattr(
        it,
        "check_family",
        lambda *args: calls.append(args) or (2, ["NO VERIFICABLE familia"]),
    )
    w = _570_world(tmp_path, False, _570_GUARD, f"{TICKET}: retoque")
    head = _git(w.motor, "rev-parse", "HEAD")
    rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)
    _570_parado("c-01:", w, head, rc, lines, 1, "FAIL unblock-trace")
    assert calls == [], f"c-01: llamadas={calls!r}"


@pytest.mark.parametrize("cherry_pick", [False, True], ids=["ff", "cp"])
def test_570_d02_con_marca_entra(tmp_path: Path, cherry_pick: bool) -> None:
    """Before: la ventana guard tiene la marca no preexistente.
    During: ejecuta la integracion 570 en ff o cherry-pick.
    After: el commit marcado se integra y escribe un recibo.
    """
    caso = f"d-02 {'cp' if cherry_pick else 'ff'}:"
    w = _570_world(
        tmp_path,
        cherry_pick,
        _570_GUARD,
        f"{TICKET}: retoque\n\nNOT_PREEXISTING_UNBLOCK: {TICKET}",
    )
    head = _git(w.motor, "rev-parse", "HEAD")
    rc, lines = it.integrate(
        TICKET, "candidate", w.destino, w.motor, cherry_pick=cherry_pick
    )
    _570_integrado(caso, w, head, rc, lines)
    nuevo = _git(w.motor, "rev-parse", "HEAD")
    assert it.receipt_path(w.destino, nuevo).is_file(), f"{caso} recibo={nuevo}"


@pytest.mark.parametrize(
    ("cherry_pick", "marcada"),
    [(False, False), (True, False), (False, True), (True, True)],
    ids=["sin_ff", "sin_cp", "con_ff", "con_cp"],
)
def test_570_d03_asunto_declarativo(
    tmp_path: Path, cherry_pick: bool, marcada: bool
) -> None:
    """Before: el asunto declarativo requiere una marca de traza.
    During: prueba las variantes ff y cherry-pick con y sin marca.
    After: solo las variantes marcadas llegan a integrar.
    """
    sufijo = f"\n\nPREEXISTING_GATE_UNBLOCK: {TICKET}" if marcada else ""
    mensaje = f"hotfix: {TICKET}: retoque{sufijo}"
    caso = f"d-03 {'con' if marcada else 'sin'}_{'cp' if cherry_pick else 'ff'}:"
    w = _570_world(tmp_path, cherry_pick, ("scripts/check_example.py",), mensaje)
    head = _git(w.motor, "rev-parse", "HEAD")
    rc, lines = it.integrate(
        TICKET, "candidate", w.destino, w.motor, cherry_pick=cherry_pick
    )
    if marcada:
        _570_integrado(caso, w, head, rc, lines)
    else:
        _570_parado(
            caso,
            w,
            head,
            rc,
            lines,
            1,
            f"FAIL unblock-trace {TICKET}: 1 finding(s) en ",
        )
        hallazgo = f"FAIL: {w.tip}: declarative unblock without trace"
        assert hallazgo in lines, f"{caso} hallazgo={hallazgo!r} lines={lines!r}"


def test_570_c03_rc0_sin_lineas(tmp_path: Path) -> None:
    """Before: la ventana limpia no contiene candidatos de desbloqueo.
    During: llama directamente al gate con la ventana de integracion.
    After: el gate devuelve exactamente rc cero y ninguna linea.
    """
    w = _570_world(tmp_path, False, ("src/c.py",), f"{TICKET}: limpio")
    head = _git(w.motor, "rev-parse", "HEAD")
    resultado = it.check_unblock_trace_gate(TICKET, w.motor, f"{head}..{w.tip}")
    assert resultado == (0, []), f"c-03: resultado={resultado!r}"


@pytest.mark.parametrize("cherry_pick", [False, True], ids=["ff", "cp"])
def test_570_d04_ventana_motor_y_script(
    tmp_path: Path, monkeypatch, cherry_pick: bool
) -> None:
    """Before: la integracion tiene una ventana ff o cherry-pick calculable.
    During: captura el subprocess del gate y compara su CLI completo.
    After: el script y el motor usados son los correctos y la integracion termina.
    """
    w = _570_world(tmp_path, cherry_pick, ("src/c.py",), f"{TICKET}: limpio")
    head = _git(w.motor, "rev-parse", "HEAD")
    merge_base = _git(w.motor, "merge-base", head, "candidate") if cherry_pick else head
    rango = f"{merge_base}..{w.tip}"
    seen: list[list[str]] = []
    original = it.subprocess.run
    monkeypatch.setattr(it.subprocess, "run", _570_capture_runner(original, seen))
    rc, lines = it.integrate(
        TICKET, "candidate", w.destino, w.motor, cherry_pick=cherry_pick
    )
    from scripts import check_unblock_trace

    esperado = [
        sys.executable,
        str(Path(check_unblock_trace.__file__).resolve()),
        "--motor-root",
        str(w.motor),
        "--range",
        rango,
    ]
    caso = f"d-04 {'cp' if cherry_pick else 'ff'}:"
    assert seen == [esperado], f"{caso} argv={seen!r} esperado={esperado!r}"
    _570_integrado(caso, w, head, rc, lines)


@pytest.mark.parametrize(
    "modo", ["attest", "check_family"], ids=["attest", "check_family"]
)
def test_570_d05_modos_que_no_miran(tmp_path: Path, monkeypatch, modo: str) -> None:
    """Before: los modos attest y check-family no deben mirar la traza.
    During: sustituye el gate por un doble y ejecuta el modo seleccionado.
    After: no hay llamadas al gate y ambos modos terminan con rc cero.
    """
    calls: list[tuple[Any, ...]] = []
    monkeypatch.setattr(
        it,
        "check_unblock_trace_gate",
        lambda *args: calls.append(args) or (0, []),
        raising=False,
    )
    w = _570_world(tmp_path, False, _570_GUARD, f"{TICKET}: retoque")
    if modo == "attest":
        _git(w.motor, "merge", "-q", "--ff-only", "candidate")
        rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor, attest=True)
    else:
        monkeypatch.setattr(
            it, "check_family", lambda *args: (0, ["OK familia de prueba"])
        )
        rc = it.main(
            [
                "--ticket",
                TICKET,
                "--candidate",
                "candidate",
                "--project-root",
                str(w.destino),
                "--motor-root",
                str(w.motor),
                "--check-family",
            ]
        )
        lines = []
    assert calls == [], f"d-05 {modo}: llamadas={calls!r}"
    assert rc == 0, f"d-05 {modo}: rc={rc} lines={lines!r}"
    if modo == "attest":
        recibos = _570_recibos(w)
        assert len(recibos) == 1, f"d-05 attest: recibos={recibos!r}"


@pytest.mark.parametrize("cherry_pick", [False, True], ids=["ff", "cp"])
def test_570_d05b_lo_de_fuera_no_para(
    tmp_path: Path, monkeypatch, cherry_pick: bool
) -> None:
    """Before: un commit ajeno sin marca queda fuera de la ventana del ticket.
    During: integra un commit limpio y registra la llamada real al gate.
    After: el commit ajeno no bloquea y la ventana observada es la esperada.
    """
    w = _570_world(
        tmp_path, cherry_pick, ("src/c.py",), f"{TICKET}: limpio", ajeno=True
    )
    head = _git(w.motor, "rev-parse", "HEAD")
    merge_base = _git(w.motor, "merge-base", head, "candidate") if cherry_pick else head
    rango = f"{merge_base}..{w.tip}"
    calls: list[tuple[Any, ...]] = []
    caso = f"d-05b {'cp' if cherry_pick else 'ff'}:"
    real = getattr(it, "check_unblock_trace_gate", None)
    monkeypatch.setattr(
        it,
        "check_unblock_trace_gate",
        lambda *args: calls.append(args) or real(*args),
        raising=False,
    )
    rc, lines = it.integrate(
        TICKET, "candidate", w.destino, w.motor, cherry_pick=cherry_pick
    )
    _570_integrado(caso, w, head, rc, lines)
    assert calls == [(TICKET, w.motor, rango)], f"{caso} llamadas={calls!r}"


def test_570_d06_mensaje_que_se_copia(tmp_path: Path) -> None:
    """Before: el mundo fallido vive bajo una ruta con espacio.
    During: ejecuta el wrapper y copia la orden reproducible con `shlex`.
    After: el contrato self-service reproduce el mismo finding y conserva el HEAD.
    """
    import shlex

    root = tmp_path / "con espacio"
    root.mkdir()
    w = _570_world(root, False, _570_GUARD, f"{TICKET}: retoque")
    head = _git(w.motor, "rev-parse", "HEAD")
    result = _run(w)
    lines = result.stdout.splitlines()
    rango = f"{head}..{w.tip}"
    hallazgo = f"FAIL: {w.tip}: unclassified corrected non-declarative candidate"
    assert result.returncode == 1, (
        f"d-06: rc={result.returncode} stdout={result.stdout!r} stderr={result.stderr!r}"
    )
    assert lines[0] == f"FAIL unblock-trace {TICKET}: 1 finding(s) en {rango}", (
        f"d-06: primera={lines[0]!r}"
    )
    assert hallazgo in lines[1:], f"d-06: hallazgo={hallazgo!r} lines={lines!r}"
    reproducir = [line for line in lines if line.startswith("reproducir: ")]
    assert len(reproducir) == 1, f"d-06: reproducir={reproducir!r}"
    command = reproducir[0].removeprefix("reproducir: ")
    rerun = subprocess.run(
        shlex.split(command), cwd=w.motor, capture_output=True, text=True
    )
    assert rerun.returncode == 1, (
        f"d-06: ejecucion rc={rerun.returncode} salida={rerun.stdout!r}"
    )
    assert hallazgo in rerun.stdout, (
        f"d-06: ejecucion salida={rerun.stdout!r} hallazgo={hallazgo!r}"
    )
    from scripts import check_unblock_trace

    orden = f'"{Path(sys.executable).as_posix()}" "{Path(check_unblock_trace.__file__).resolve().as_posix()}" --motor-root "{w.motor.resolve().as_posix()}" --range {rango}'
    assert command == orden, f"d-06: orden={command!r} esperado={orden!r}"
    index = lines.index(reproducir[0])
    assert lines[index + 1] == '(en PowerShell antepon "& " al comando)', (
        f"d-06: powershell={lines[index + 1]!r}"
    )
    revalidar = [line for line in lines if line.startswith("revalidar: ")]
    assert (
        len(revalidar) == 1
        and f" PREEXISTING_GATE_UNBLOCK: {TICKET} " in revalidar[0]
        and f" NOT_PREEXISTING_UNBLOCK: {TICKET} " in revalidar[0]
        and "integrate_ticket" in revalidar[0]
    ), f"d-06: revalidar={revalidar!r}"
    actual_head = _git(w.motor, "rev-parse", "HEAD")
    assert actual_head == head, f"d-06: head={actual_head} esperado={head}"
    recibos = _570_recibos(w)
    assert not recibos, f"d-06: recibos={recibos!r}"


def test_570_d06b_tras_enmendar_se_reintegra(tmp_path: Path) -> None:
    """Before: la primera integracion falla y emite una orden reproducible.
    During: enmienda el commit con la marca y vuelve a integrar con ventana nueva.
    After: la orden vieja sigue fallando y la segunda integracion escribe recibo.
    """
    import shlex

    w = _570_world(tmp_path, False, _570_GUARD, f"{TICKET}: retoque")
    head = _git(w.motor, "rev-parse", "HEAD")
    primera_rc, primera_lines = it.integrate(TICKET, "candidate", w.destino, w.motor)
    assert primera_rc == 1, f"d-06b: primera rc={primera_rc} lines={primera_lines!r}"
    reproducir = [line for line in primera_lines if line.startswith("reproducir: ")]
    assert len(reproducir) == 1, f"d-06b: reproducir={reproducir!r}"
    vieja = reproducir[0].removeprefix("reproducir: ")
    _git(
        w.cand,
        "commit",
        "-q",
        "--amend",
        "-m",
        f"{TICKET}: retoque\n\nNOT_PREEXISTING_UNBLOCK: {TICKET}",
    )
    nuevo_tip = _git(w.cand, "rev-parse", "HEAD")
    _545_set_tip(w, nuevo_tip)
    vieja_result = subprocess.run(
        shlex.split(vieja), cwd=w.motor, capture_output=True, text=True
    )
    assert vieja_result.returncode == 1, (
        f"d-06b: vieja rc={vieja_result.returncode} salida={vieja_result.stdout!r}"
    )
    rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)
    _570_integrado("d-06b:", w, head, rc, lines)


@pytest.mark.parametrize(
    "modo",
    ["import", "oserror", "traceback", "operativo", "rc2"],
    ids=["import", "oserror", "traceback", "operativo", "rc2"],
)
def test_570_d07_no_verificable(tmp_path: Path, monkeypatch, modo: str) -> None:
    """Before: el verificador puede no ser importable, ejecutable o fiable.
    During: inyecta cada fallo de carga o resultado del subprocess.
    After: la integracion devuelve NO VERIFICABLE y deja intactos motor y recibos.
    """
    w = _570_world(tmp_path, False, _570_GUARD, f"{TICKET}: retoque")
    head = _git(w.motor, "rev-parse", "HEAD")
    if modo == "import":
        import scripts

        monkeypatch.setitem(sys.modules, "scripts.check_unblock_trace", None)
        monkeypatch.setitem(sys.modules, "check_unblock_trace", None)
        monkeypatch.delattr(scripts, "check_unblock_trace", raising=False)
    else:
        monkeypatch.setattr(
            it.subprocess, "run", _570_variant_runner(it.subprocess.run, modo)
        )
    rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)
    _570_parado(
        f"d-07 {modo}:",
        w,
        head,
        rc,
        lines,
        2,
        f"NO VERIFICABLE unblock-trace {TICKET}: ",
    )
    if modo == "traceback":
        assert any("Traceback (most recent call last):" in line for line in lines), (
            f"d-07 traceback: rc_crudo={lines!r}"
        )
    if modo == "operativo":
        assert any("FAIL: git rev-list 'x': fatal" in line for line in lines), (
            f"d-07 operativo: rc_crudo={lines!r}"
        )
    if modo == "rc2":
        assert any("FAIL: " + "a" * 40 + ": algo" in line for line in lines), (
            f"d-07 rc2: solo_hallazgos={lines!r}"
        )


def _428g_mundo(tmp_path: Path, cherry: bool) -> World:
    """Before: no existe aun el mundo especifico de 428g.
    During: construir cambios en fuente y documento, y opcionalmente divergir M.
    After: devolver un mundo con tip refrescado y evidencia de familia valida.
    """
    w = _non_ff_world(
        tmp_path,
        flight_change=("vuelo_428g.txt", "ajeno\n", "flight_change")
        if cherry
        else None,
        extra_base_files={
            "lib/calc.py": "def doble(x):\n    return x * 2\n",
            "tests/unit/test_calc_428g.py": (
                "from lib.calc import doble\n\n\n"
                "def test_dos():\n    assert doble(2) == 4\n\n\n"
                "def test_uno():\n    assert doble(1) == 2\n"
            ),
            "docs/y.md": "version vieja\n",
            "tests/unit/test_lee_428g.py": (
                "from pathlib import Path\n\n\n"
                "def test_lee():\n    assert Path('docs/y.md').read_text()\n"
            ),
        },
    )
    _commit(
        w.cand, "lib/calc.py", "def doble(x):\n    return x * 3\n", f"{TICKET}: calc"
    )
    w.tip = _commit(w.cand, "docs/y.md", "version nueva\n", f"{TICKET}: docs")
    _write_family_evidence(
        w.destino,
        w.tip,
        [("nan_api", "deepseek-v4-flash"), ("kilo", "nan/glm5.3-flash")],
    )
    return w


def _428g_llama(w: World, capsys, *extra: str) -> tuple[int, list[str]]:
    """Before: w contiene una integracion de prueba y sus argumentos extra.
    During: invocar main con rutas explicitas y capturar solo stdout no vacio.
    After: devolver el codigo de salida y sus lineas en el orden emitido.
    """
    capsys.readouterr()
    try:
        rc = it.main(
            [
                "--ticket",
                TICKET,
                "--candidate",
                w.tip,
                "--project-root",
                str(w.destino),
                "--motor-root",
                str(w.motor),
                *extra,
            ]
        )
    except SystemExit as exc:
        rc = int(exc.code or 0)
    return rc, capsys.readouterr().out.splitlines()


def _428g_corre(monkeypatch, *estados: str) -> list[list[str]]:
    """Before: estados describe the results wanted by each focal tranche.
    During: replace suite_preflight._run_candidates and record every candidate list.
    After: return the recorded lists while reporting green or the requested failure.
    """
    from scripts.flight import suite_preflight as sp

    llamadas: list[list[str]] = []
    secuencia = list(estados)

    def corre(_root, candidates, **_kwargs):
        """Before: receive one focal tranche from the production selector.
        During: record it and return the next scripted execution status.
        After: expose green or red execution data to the selector.
        """
        llamadas.append(list(candidates))
        estado = secuencia.pop(0) if secuencia else "green"
        if estado == "red":
            return {"status": "red", "first_red": candidates[0]}
        return {"status": "green", "first_red": None}

    monkeypatch.setattr(sp, "_run_candidates", corre)
    return llamadas


@pytest.mark.parametrize(
    "caso",
    ["ff", "cherry", "sin_candidatas", "solo_segundo", "attest", "sin_lista"],
    ids=["ff", "cherry", "sin_candidatas", "solo_segundo", "attest", "sin_lista"],
)
def test_428g_g01_the_receipt_says_what_ran(tmp_path, monkeypatch, capsys, caso):
    """Before: prepare candidate and focal tranches for one receipt mode.
    During: integrate through main while recording the runner inputs.
    After: receipt focales and runner calls match the specified tranche contract.
    """
    cherry = caso == "cherry"
    modo = caso
    w = (
        _428g_mundo(tmp_path, cherry)
        if modo not in {"sin_candidatas", "solo_segundo"}
        else None
    )
    if modo == "sin_candidatas":
        w = _world(tmp_path / "plain", extra_base_files={"lib/calc.py": "x = 1\n"})
        llamadas = _428g_corre(monkeypatch)
    elif modo == "solo_segundo":
        w = _world(
            tmp_path / "second",
            extra_base_files={
                "docs/y.md": "version vieja\n",
                "tests/unit/test_lee_428g.py": "from pathlib import Path\n\n\ndef test_lee():\n    assert Path('docs/y.md').read_text()\n",
            },
        )
        w.tip = _commit(w.cand, "docs/y.md", "solo docs\n", f"{TICKET}: docs2")
        _write_family_evidence(
            w.destino,
            w.tip,
            [("nan_api", "deepseek-v4-flash"), ("kilo", "nan/glm5.3-flash")],
        )
        llamadas = _428g_corre(monkeypatch)
    elif modo == "attest":
        _git(w.motor, "merge", "--ff-only", w.tip)
        llamadas = _428g_corre(monkeypatch)
    elif modo == "sin_lista":
        monkeypatch.setattr(it, "_ticket_window_focales_gate", lambda *args: (0, []))
        llamadas = _428g_corre(monkeypatch)
    else:
        llamadas = _428g_corre(monkeypatch, "green")
    extra = {"cherry": ["--cherry-pick"], "attest": ["--attest"]}.get(modo, [])
    rc, _ = _428g_llama(w, capsys, *extra)
    data = (
        json.loads(
            it.receipt_path(w.destino, _git(w.motor, "rev-parse", "HEAD")).read_text(
                encoding="utf-8"
            )
        )
        if rc == 0
        else {}
    )
    expected = [
        "tests/unit/test_calc_428g.py::test_dos",
        "tests/unit/test_calc_428g.py::test_uno",
    ]
    expected_calls = [expected]
    if modo in {"ff", "cherry"}:
        expected_calls.append(["tests/unit/test_lee_428g.py::test_lee"])
    if modo == "sin_candidatas":
        expected = []
        expected_calls = []
    elif modo == "solo_segundo":
        expected_calls = [["tests/unit/test_lee_428g.py::test_lee"]]
        expected = []
    elif modo in {"attest", "sin_lista"}:
        expected = None
        expected_calls = []
    assert data.get("focales", "falta") == expected, (
        f"g-01 focales: {data.get('focales', 'falta')}"
    )
    assert llamadas == expected_calls, f"g-01 lanzadas: {llamadas}"
    assert rc == 0, f"g-01 rc: {rc}"


@pytest.mark.parametrize(
    "modo", ["con_ff", "con_cherry", "sin"], ids=["con_ff", "con_cherry", "sin"]
)
def test_428g_g02_the_number_reaches_the_receipt(tmp_path, monkeypatch, capsys, modo):
    """Before: prepare an ff, cherry-pick, or legacy integration world.
    During: replace focal execution and call main with the selected number.
    After: the receipt preserves that number and the current receipt fields.
    """
    w = _428g_mundo(tmp_path, modo == "con_cherry")
    _428g_corre(monkeypatch, "green")
    n1 = "1" * 32
    extra = (["--cherry-pick"] if modo == "con_cherry" else []) + (
        ["--llamada", n1] if modo != "sin" else []
    )
    rc, _ = _428g_llama(w, capsys, *extra)
    data = json.loads(
        it.receipt_path(w.destino, _git(w.motor, "rev-parse", "HEAD")).read_text(
            encoding="utf-8"
        )
    )
    llamada = n1 if modo != "sin" else None
    resto = {k: v for k, v in data.items() if k not in {"llamada", "focales"}}
    esperado = {
        "schema",
        "ticket",
        "tip",
        "base_head",
        "head_after",
        "mode",
        "merged",
        "audit_ok",
        "debt",
        "ts",
        "level",
        "reasons",
        "prev_level",
    }
    if modo == "con_cherry":
        esperado.update({"audited_tip", "merge_base", "blobs"})
    assert data.get("llamada") == llamada, f"g-02 llamada: {data.get('llamada')}"
    assert set(resto) == esperado, f"g-02 resto: {resto}"
    assert rc == 0, f"g-02 rc: {rc}"


@pytest.mark.parametrize(
    "caso",
    ["corta", "mayusculas", "vacia", "attest", "check_family"],
    ids=["corta", "mayusculas", "vacia", "attest", "check_family"],
)
def test_428g_g02_a_bad_number_changes_nothing(tmp_path, monkeypatch, capsys, caso):
    """Before: prepare a world and an invalid or incompatible call number.
    During: call main without allowing focal execution to run.
    After: validation returns rc 2 before HEAD, receipts, or runner state changes.
    """
    w = _428g_mundo(tmp_path, False)
    llamadas = _428g_corre(monkeypatch)
    head = _git(w.motor, "rev-parse", "HEAD")
    value = "A" * 32 if caso == "mayusculas" else ("1" * 31 if caso == "corta" else "")
    extra = ["--llamada", value]
    if caso == "attest":
        _git(w.motor, "merge", "--ff-only", w.tip)
        head = _git(w.motor, "rev-parse", "HEAD")
        extra = ["--attest", "--llamada", "1" * 32]
    if caso == "check_family":
        extra = ["--check-family", "--llamada", "1" * 32]
    rc, lines = _428g_llama(w, capsys, *extra)
    receipts = list((w.destino / it.RECEIPTS_REL).glob("*.json"))
    assert rc == 2, f"g-02 rc: {rc}"
    assert lines[0].startswith("NO VERIFICABLE --llamada"), f"g-02 linea: {lines[0]}"
    assert _git(w.motor, "rev-parse", "HEAD") == head, (
        f"g-02 head: {_git(w.motor, 'rev-parse', 'HEAD')}"
    )
    assert receipts == [], f"g-02 recibos: {receipts}"
    assert llamadas == [], f"g-02 lanzadas: {llamadas}"


@pytest.mark.parametrize(
    "caso", ["otro", "roto", "ilegible"], ids=["otro", "roto", "ilegible"]
)
def test_428g_g03_a_used_number_stops_before_anything(
    tmp_path, monkeypatch, capsys, caso
):
    """Before: place the call number in another, broken, or unreadable receipt.
    During: spy on auditing and invoke the integration entry point.
    After: reject before audit, focal execution, or HEAD mutation.
    """
    w = _428g_mundo(tmp_path, False)
    n1 = "1" * 32
    receipts = w.destino / it.RECEIPTS_REL
    receipts.mkdir(parents=True, exist_ok=True)
    if caso == "otro":
        it.write_receipt(w.destino, _receipt(w.base, llamada=n1))
    elif caso == "roto":
        (receipts / ("4" * 40 + ".json")).write_text(
            '{"llamada": "' + n1, encoding="utf-8"
        )
    else:
        (receipts / ("c" * 40 + ".json")).mkdir()
    llamadas = _428g_corre(monkeypatch)
    audit_calls: list[object] = []
    original = it._audit_line

    def espia(*args, **kwargs):
        """Before: production audit is available for delegation.
        During: record every audit invocation and call the original function.
        After: return the original audit result unchanged.
        """
        audit_calls.append(args)
        return original(*args, **kwargs)

    monkeypatch.setattr(it, "_audit_line", espia)
    head = _git(w.motor, "rev-parse", "HEAD")
    rc, lines = _428g_llama(w, capsys, "--llamada", n1)
    assert rc == 2, f"g-03 rc: {rc}"
    assert lines == ["NO VERIFICABLE --llamada ya usada o no comprobable"], (
        f"g-03 linea: {lines}"
    )
    assert audit_calls == [], f"g-03 auditorias: {audit_calls}"
    assert llamadas == [], f"g-03 lanzadas: {llamadas}"
    assert _git(w.motor, "rev-parse", "HEAD") == head, (
        f"g-03 head: {_git(w.motor, 'rev-parse', 'HEAD')}"
    )


def test_428g_g03_a_red_call_does_not_spend_it(tmp_path, monkeypatch, capsys):
    """Before: the first focal tranche is red and the second attempt is green.
    During: call the door twice with the same number and a real focal gate path.
    After: the failed call leaves no receipt and the retry writes that number.
    """
    w = _428g_mundo(tmp_path, False)
    n1 = "1" * 32
    _428g_corre(monkeypatch, "red", "green")
    rc1, _ = _428g_llama(w, capsys, "--llamada", n1)
    rc2, _ = _428g_llama(w, capsys, "--llamada", n1)
    receipt = it.receipt_path(w.destino, w.tip)
    data = json.loads(receipt.read_text(encoding="utf-8")) if receipt.is_file() else {}
    assert rc1 == 1, f"g-03 primera: {rc1}"
    assert rc2 == 0, f"g-03 segunda: {rc2}"
    assert data.get("llamada") == n1, f"g-03 recibo: {data.get('llamada')}"


@pytest.mark.parametrize("cherry", [False, True], ids=["ff", "cherry"])
def test_428g_g04_a_dead_receipt_does_not_survive(
    tmp_path, monkeypatch, capsys, cherry
):
    """Before: integrate once, rewind M, and prepare a failing second receipt write.
    During: integrate the same candidate again with a fresh call number.
    After: the dead receipt is gone and both contrast calls fail closed.
    """
    w = _428g_mundo(tmp_path, cherry)
    n1 = "1" * 32
    n2 = "2" * 32
    if cherry:
        monkeypatch.setenv("GIT_COMMITTER_DATE", "2026-12-28T00:00:00+00:00")
    _428g_corre(monkeypatch, "green", "green")
    extra = ["--llamada", n1] + (["--cherry-pick"] if cherry else [])
    original_head = _git(w.motor, "rev-parse", "HEAD")
    rc1, _ = _428g_llama(w, capsys, *extra)
    first_head = _git(w.motor, "rev-parse", "HEAD")
    _git(w.motor, "reset", "--hard", original_head)

    def falla(*args, **kwargs):
        """Before: receipt writing is normally available.
        During: raise the requested operating-system write failure.
        After: never return and let the door report the failure.
        """
        raise OSError("no se puede escribir")

    monkeypatch.setattr(it, "write_receipt", falla)
    extra = ["--llamada", n2] + (["--cherry-pick"] if cherry else [])
    rc2, _ = _428g_llama(w, capsys, *extra)
    receipts = list((w.destino / it.RECEIPTS_REL).glob("*.json"))
    from scripts.flight import gate_focales as gf, suite_preflight as sp

    target = w.motor / "scripts" / "flight"
    target.mkdir(parents=True, exist_ok=True)
    for module in (sp, it):
        shutil.copyfile(Path(module.__file__), target / Path(module.__file__).name)
    contrast = [
        gf.main(
            [
                "--contraste",
                "--llamada",
                number,
                "--candidate",
                w.tip,
                "--motor-root",
                str(w.motor),
                "--project-root",
                str(w.destino),
                "--soltadas",
                "docs/y.md",
            ]
        )
        for number in (n1, n2)
    ]
    assert rc1 == 0, f"g-04 inicial: {rc1}"
    assert _git(w.motor, "rev-parse", "HEAD") == first_head, (
        f"g-04 mismo: {_git(w.motor, 'rev-parse', 'HEAD')}"
    )
    assert receipts == [], f"g-04 recibos: {receipts}"
    assert rc2 == 2, f"g-04 rc: {rc2}"
    assert contrast == [2, 2], f"g-04 contraste: {contrast}"


@pytest.mark.parametrize("cherry", [False, True], ids=["ff", "cherry"])
def test_428g_g04_what_cannot_be_deleted_is_said(tmp_path, monkeypatch, capsys, cherry):
    """Before: make receipt deletion fail in the integration receipt directory.
    During: invoke ff or cherry-pick through main.
    After: report the mode-specific refusal and whether HEAD moved.
    """
    w = _428g_mundo(tmp_path, cherry)
    if not cherry:
        it.write_receipt(w.destino, _receipt(w.tip))
    original = Path.unlink

    def no_borrar(path, *args, **kwargs):
        """Before: Path.unlink is the real filesystem deletion operation.
        During: refuse only deletions inside integration_receipts.
        After: delegate every other deletion to the original operation.
        """
        if path.parent.name == "integration_receipts":
            raise PermissionError("bloqueado")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", no_borrar)
    _428g_corre(monkeypatch, "green")
    before = _git(w.motor, "rev-parse", "HEAD")
    rc, lines = _428g_llama(
        w, capsys, "--llamada", "1" * 32, *(["--cherry-pick"] if cherry else [])
    )
    after = _git(w.motor, "rev-parse", "HEAD")
    assert rc == 2, f"g-04 rc: {rc}"
    if cherry:
        assert "el HEAD ya avanzo" in lines[0], f"g-04 linea: {lines[0]}"
        assert after != before, f"g-04 head: {after}"
    else:
        assert lines[0].startswith("NO VERIFICABLE recibo anterior no borrado"), (
            f"g-04 linea: {lines[0]}"
        )
        assert after == before, f"g-04 head: {after}"


def test_428g_g04_attest_deletes_nothing(tmp_path, monkeypatch, capsys):
    """Before: integrate a tip and retain its valid receipt.
    During: attest the same tip while making receipt writing fail.
    After: attest reports rc 2 without deleting the prior receipt.
    """
    w = _428g_mundo(tmp_path, False)
    n1 = "1" * 32
    _428g_corre(monkeypatch, "green")
    rc1, _ = _428g_llama(w, capsys, "--llamada", n1)

    def falla(*args, **kwargs):
        """Before: receipt writing is normally available.
        During: raise the requested operating-system write failure.
        After: never return and let the door report the failure.
        """
        raise OSError("no se puede escribir")

    monkeypatch.setattr(it, "write_receipt", falla)
    rc2, _ = _428g_llama(w, capsys, "--attest")
    receipt = it.receipt_path(w.destino, w.tip)
    data = json.loads(receipt.read_text(encoding="utf-8")) if receipt.is_file() else {}
    assert data.get("llamada") == n1, f"g-04 recibo: {data.get('llamada')}"
    assert rc2 == 2, f"g-04 rc: {rc2}"
    assert rc1 == 0, f"g-04 inicial: {rc1}"


def test_428g_g10_old_and_new_receipts_close(tmp_path, monkeypatch, capsys):
    """Before: store an old-schema receipt beside a newly written receipt.
    During: validate both commits with verify_receipts after integration.
    After: historical and current receipts both satisfy the closeout reader.
    """
    w = _428g_mundo(tmp_path, False)
    it.write_receipt(w.destino, _receipt(w.base))
    _428g_corre(monkeypatch, "green")
    rc, _ = _428g_llama(w, capsys, "--llamada", "1" * 32)
    problems, _notes = it.verify_receipts(w.destino, f"{w.base}\n{w.tip}\n", w.motor)
    old = json.loads(it.receipt_path(w.destino, w.base).read_text(encoding="utf-8"))
    new = json.loads(it.receipt_path(w.destino, w.tip).read_text(encoding="utf-8"))
    assert problems == [], f"g-10 problemas: {problems}"
    assert (
        "llamada" not in old
        and "focales" not in old
        and "llamada" in new
        and "focales" in new
    ), f"g-10 claves: {(old, new)}"
    assert rc == 0, f"g-10 rc: {rc}"
