"""Receipt-level acceptance tests for ``check_memory_admission.py``.

Before: the test world contains only temporary motor and destination trees.
During: each case drives the public ``main`` entry point and checks its result.
After: receipt validity, inventory, provenance, and wiring contracts are pinned.
"""

from __future__ import annotations

import ast
import hashlib
import importlib.util
import io
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from scripts import session_close_observations


REPO = Path(__file__).resolve().parents[2]
_SPEC = importlib.util.spec_from_file_location(
    "check_memory_admission_under_test", REPO / "scripts" / "check_memory_admission.py"
)
MOD = importlib.util.module_from_spec(_SPEC)
assert _SPEC.loader is not None
_SPEC.loader.exec_module(MOD)


def _archive(path: Path, count: int, prefix: str) -> None:
    path.mkdir(parents=True, exist_ok=True)
    path.joinpath("observations.2026-12.jsonl").write_text(
        "".join(
            json.dumps(
                {"id": f"{prefix}-{index}", "signal": f"{prefix} signal {index}"}
            )
            + "\n"
            for index in range(count)
        ),
        encoding="utf-8",
    )


def _backlog(path: Path, ticket: str, title: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"| Ticket | Titulo |\n|---|---|\n| {ticket} | {title} |\n",
        encoding="utf-8",
    )


@pytest.fixture
def mundo(tmp_path, monkeypatch):
    """Before: no project files exist; during: build isolated motor/destino data."""
    motor = tmp_path / "motor"
    destino = tmp_path / "destino"
    motor.mkdir()
    destino.mkdir()
    (motor / ".claude").mkdir()
    (destino / ".claude").mkdir()
    _archive(motor / ".agent/runtime/memory/archive", 1, "motor")
    _archive(destino / ".agent/runtime/memory/archive", 2, "destino")
    collab = destino / ".agent/collaboration"
    collab.mkdir(parents=True)
    (collab / "STATE.md").write_text(
        "ACTIVE_TICKET: WOT-2026-216c\nSTATUS: IN_PROGRESS\n", encoding="utf-8"
    )
    _backlog(collab / "backlog.md", "WOT-2026-100a", "alpha backlog")
    _backlog(collab / "_archive/backlog_done.md", "WOT-2026-100b", "beta done")
    memory = destino / ".agent/runtime/memory/MEMORY.md"
    memory.parent.mkdir(parents=True, exist_ok=True)
    memory.write_text("# Memory\n- one\n- two\n- three\n", encoding="utf-8")
    config = tmp_path / "config"
    (config / "projects/p/memory").mkdir(parents=True)
    (config / "projects/p/memory/x.md").write_text(
        "# Private\n- one\n- two\n- three\n", encoding="utf-8"
    )
    monkeypatch.setattr(MOD, "MOTOR_ROOT", motor)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sesion-1")
    monkeypatch.chdir(destino)
    return {
        "tmp": tmp_path,
        "motor": motor,
        "destino": destino,
        "config": config,
        "monkeypatch": monkeypatch,
        "counter": 0,
    }


def _steps(**overrides):
    steps = {
        name: {"estado": "hecho", "motivo": "medido"}
        for name in (*MOD.STEPS_BEFORE, *MOD.STEPS_AFTER)
    }
    steps.update(overrides)
    return steps


def _tool_input(path: Path, tool_name: str, fields: dict) -> dict:
    return {"file_path": str(path), **fields}


def _solicitud(
    mundo,
    tool_name: str = "Write",
    tool_input: dict | None = None,
    *,
    decision: str = "nueva",
    human_approved: bool = True,
    pasos: dict | None = None,
    manual: bool = False,
) -> tuple[Path, dict]:
    if tool_input is None:
        tool_input = _tool_input(
            mundo["destino"] / "target.md", tool_name, {"content": "alpha signal"}
        )
    request = {
        "tool_name": tool_name,
        "tool_input": tool_input,
        "destinos": ["destino"],
        "decision": decision,
        "vecinos": [{"ruta": "memory/archive", "id": "obs-1", "motivo": "similar"}],
        "human_approved": human_approved,
        "pasos": pasos or _steps(),
    }
    if manual:
        request["lectura_manual"] = {"motivo": "barrido no disponible"}
    mundo["counter"] += 1
    path = mundo["tmp"] / f"solicitud-{mundo['counter']}.json"
    path.write_text(json.dumps(request, ensure_ascii=False), encoding="utf-8")
    return path, request


def _emite(mundo, capsys, request: Path, root: Path | None = None, session_id=None):
    args = [
        "--emit",
        "--solicitud",
        str(request),
        "--repo-root",
        str(root or mundo["destino"]),
    ]
    if session_id is not None:
        args.extend(["--session-id", session_id])
    rc = MOD.main(args)
    captured = capsys.readouterr()
    return rc, captured.out + captured.err


def _sobre(request: dict, session_id: str = "sesion-1") -> dict:
    return {
        "tool_name": request["tool_name"],
        "tool_input": request["tool_input"],
        "session_id": session_id,
    }


def _comprueba(mundo, monkeypatch, capsys, request: dict, root: Path | None = None):
    raw = json.dumps(_sobre(request), ensure_ascii=False).encode("utf-8")
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(raw)))
    args = ["--check", "--repo-root", str(root or mundo["destino"])]
    rc = MOD.main(args)
    captured = capsys.readouterr()
    return rc, captured.out + captured.err


def _recibos(mundo) -> list[Path]:
    return sorted((mundo["destino"] / MOD.RECEIPTS_REL).glob("*.json"))


def _recibos_en(root: Path) -> list[Path]:
    return sorted((root / MOD.RECEIPTS_REL).glob("*.json"))


def _receipt(mundo) -> tuple[Path, dict]:
    path = _recibos(mundo)[0]
    return path, json.loads(path.read_text(encoding="utf-8"))


def _reescribe(mundo, path: Path, mutate) -> None:
    receipt = json.loads(path.read_text(encoding="utf-8"))
    receipt_id = receipt.get("id", "receipt-before-edit")
    mutate(receipt)
    data = MOD._receipt_bytes(receipt)
    path.write_bytes(data)
    ledger = path.parent / MOD.LEDGER_NAME
    line = MOD._canonical_json(
        {"id": receipt_id, "sha256": hashlib.sha256(data).hexdigest()}
    ).decode("utf-8")
    with ledger.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(line + "\n")


def _semilla_recibo(mundo, request: dict) -> Path:
    file_path = Path(request["tool_input"]["file_path"]).resolve()
    inventory, _scan_files, reasons = MOD._inventory(
        mundo["destino"], file_path, MOD._private_path(file_path), False
    )
    assert not reasons
    now = datetime.now(timezone.utc)
    receipt = {
        "id": "rec-seed",
        "emisor": MOD.EMITTER,
        "emision": now.isoformat(),
        "caducidad": (now + MOD.LIFETIME).isoformat(),
        "ticket": MOD._ticket(mundo["destino"]),
        "session_id": "sesion-1",
        "file_path": str(file_path),
        "tool_name": request["tool_name"],
        "tool_input_resumen": MOD._tool_summary(request["tool_input"]),
        "contenido_sha256": MOD._content_sha256(
            request["tool_name"], request["tool_input"]
        ),
        "destino_antes": MOD._destination_before(file_path),
        "inventario": inventory,
        "destinos": request["destinos"],
        "decision": "nueva",
        "vecinos": request["vecinos"],
        "human_approved": request["human_approved"],
        "pasos": request["pasos"],
    }
    return MOD._write_receipt(mundo["destino"], receipt)


def _snapshot(root: Path) -> list[tuple[str, bytes]]:
    return sorted(
        (str(path.relative_to(root)), path.read_bytes())
        for path in root.rglob("*")
        if path.is_file()
    )


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Run one isolated Git command with explicit toy-repository identity."""
    return subprocess.run(
        [
            "git",
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "core.autocrlf=false",
            *args,
        ],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    )


def _record(identifier: str | None, signal: str | None = None) -> dict[str, str]:
    """Build a compact observation record for staged-archive cases."""
    record = {
        "topic": "test",
        "signal": signal or f"signal {identifier or 'generated'}",
        "timestamp": "2026-12-30T00:00:00+00:00",
    }
    if identifier is not None:
        record["id"] = identifier
    return record


def _line(record: dict[str, object]) -> str:
    """Serialize one observation without ASCII-escaping contract characters."""
    return json.dumps(record, ensure_ascii=False) + "\n"


def _base_git_repo(tmp_path: Path, *, head: bool = True) -> tuple[Path, Path, str]:
    """Create the disposable Git repository and its committed archive seed."""
    root = tmp_path / "archive-repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    (root / ".gitignore").write_text(
        (REPO / ".gitignore").read_text(encoding="utf-8"), encoding="utf-8"
    )
    archive = root / MOD.ARCHIVE_REL / "observations.2026-11.jsonl"
    archive.parent.mkdir(parents=True)
    seed = _line(_record("obs-vieja", "vieja signal"))
    archive.write_text(seed, encoding="utf-8")
    if head:
        _git(root, "add", "-A")
        _git(root, "commit", "-q", "-m", "seed")
    return root, archive, seed


def _live(root: Path, content: str, name: str = "observations.jsonl") -> Path:
    """Write one live observations file under the disposable repository."""
    path = root / MOD.MEMORY_REL / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _archive_staged(root: Path, monkeypatch: pytest.MonkeyPatch) -> int:
    """Run the public archive guard from the requested current directory."""
    monkeypatch.chdir(root)
    return MOD.main(["--archive-staged"])


def _fusion_repo(tmp_path: Path) -> tuple[Path, Path]:
    """Prepare a no-commit merge whose incoming archive is already proven."""
    root, archive, seed = _base_git_repo(tmp_path)
    _git(root, "checkout", "-q", "-b", "archive-source")
    archive.write_text(
        seed + _line(_record("obs-rama", "rama signal")), encoding="utf-8"
    )
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "branch-archive")
    _git(root, "checkout", "-q", "main")
    (root / "marker.txt").write_text("main\n", encoding="utf-8")
    _git(root, "add", "marker.txt")
    _git(root, "commit", "-q", "-m", "main-change")
    _git(root, "merge", "--no-commit", "--no-ff", "archive-source")
    return root, archive


@pytest.mark.parametrize("case", ["recibo", "emisiones", "archive"])
def test_216c_c13_git_ignora_los_recibos(tmp_path: Path, case: str) -> None:
    """Before: Git ignore rules cover receipt paths; During: check one file; After: only receipts are ignored."""
    root, archive, _seed = _base_git_repo(tmp_path)
    receipt = root / MOD.RECEIPTS_REL / "recibo.json"
    ledger = root / MOD.RECEIPTS_REL / MOD.LEDGER_NAME
    for path in (receipt, ledger, archive):
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            path.write_text("x\n", encoding="utf-8")
    target = {"recibo": receipt, "emisiones": ledger, "archive": archive}[case]
    expected = {"recibo": 0, "emisiones": 0, "archive": 1}[case]
    result = subprocess.run(
        ["git", "check-ignore", "--no-index", "-q", str(target)],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == expected, result.stderr


@pytest.mark.parametrize("case", ["dos_preparadas", "quitada_del_disco"])
def test_216c_c18_a_mano_no_entra(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, case: str
) -> None:
    """Before: a staged archive has a new lesson; During: measure its live origin; After: the unoriginated id fails."""
    root, archive, seed = _base_git_repo(tmp_path)
    mala = _line(_record("obs-mala", "mala signal"))
    buena = _line(_record("obs-buena", "buena signal"))
    archive.write_text(
        seed + mala + (buena if case == "dos_preparadas" else ""), encoding="utf-8"
    )
    _git(root, "add", "-A")
    if case == "dos_preparadas":
        _live(root, buena)
    else:
        archive.write_text(seed, encoding="utf-8")
        _live(root, buena)
    rc = _archive_staged(root, monkeypatch)
    captured = capsys.readouterr()
    salida = captured.out + captured.err
    assert rc == 4, salida
    assert "obs-mala" in salida
    assert "--promote-id" in salida
    assert "obs-buena" not in salida


@pytest.mark.parametrize(
    "case",
    [
        "curada",
        "solo_bak",
        "bak_sin_id_archive_con_id",
        "otro_arbol",
        "viva_con_linea_a_medias",
        "arbol_enlazado",
    ],
)
def test_216c_c19_las_vias_pasan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, case: str
) -> None:
    """Before: one staged lesson has a canonical origin; During: exercise each origin route; After: rc is zero."""
    root, archive, seed = _base_git_repo(tmp_path)
    record = _record(f"obs-{case}", f"signal {case}")
    content = _line(record)
    if case == "curada":
        memory_dir = root / MOD.MEMORY_REL
        monkeypatch.setattr(session_close_observations, "MEMORY_DIR", memory_dir)
        monkeypatch.setattr(
            session_close_observations, "OBS_FILE", memory_dir / "observations.jsonl"
        )
        session_close_observations.append_observations([record])
        archive.write_text(
            session_close_observations.OBS_FILE.read_text(encoding="utf-8"),
            encoding="utf-8",
        )
    elif case == "solo_bak":
        _live(root, content, "observations.jsonl.bak.1")
        archive.write_text(seed + content, encoding="utf-8")
    elif case == "bak_sin_id_archive_con_id":
        raw = _record(None, "generated signal")
        _live(root, _line(raw), "observations.jsonl.bak.1")
        promoted = {**raw, "id": MOD.generate_stable_id(raw)}
        archive.write_text(seed + _line(promoted), encoding="utf-8")
    elif case == "otro_arbol":
        other = tmp_path / "other-tree"
        _live(other, content)
        pointer = root / ".git" / "worktrees" / "otro" / "gitdir"
        pointer.parent.mkdir(parents=True)
        pointer.write_text(str(other / ".git") + "\n", encoding="utf-8")
        archive.write_text(seed + content, encoding="utf-8")
    elif case == "viva_con_linea_a_medias":
        live = root / MOD.MEMORY_REL / "observations.jsonl"
        live.parent.mkdir(parents=True, exist_ok=True)
        live.write_text("{incompleta\n" + content, encoding="utf-8")
        archive.write_text(seed + content, encoding="utf-8")
    else:
        linked = tmp_path / "linked-tree"
        _git(root, "worktree", "add", "-q", "-b", "linked-c19", str(linked))
        principal_record = _line(record)
        _live(root, principal_record)
        linked_archive = linked / MOD.ARCHIVE_REL / "observations.2026-11.jsonl"
        linked_archive.parent.mkdir(parents=True, exist_ok=True)
        linked_archive.write_text(seed + content, encoding="utf-8")
        _git(linked, "add", "-A")
        monkeypatch.chdir(linked)
        rc = MOD.main(["--archive-staged"])
        assert rc == 0
        return
    _git(root, "add", "-A")
    rc = _archive_staged(root, monkeypatch)
    captured = capsys.readouterr()
    assert rc == 0, f"archive route failed: {case}: {captured.out}{captured.err}"


@pytest.mark.parametrize(
    "case", ["ampliada", "cambia_de_mes", "fusion", "disco_sin_stage", "sin_head"]
)
def test_216c_c20_lo_que_ya_estaba(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Before: an archive id already exists or arrives from Git; During: stage a related change; After: it passes."""
    if case == "fusion":
        root, _archive = _fusion_repo(tmp_path)
        merge_head = (root / ".git" / "MERGE_HEAD").is_file()
    elif case == "sin_head":
        root, archive, seed = _base_git_repo(tmp_path, head=False)
        _live(root, seed + _line(_record("obs-nueva", "nueva signal")))
        archive.write_text(
            seed + _line(_record("obs-nueva", "nueva signal")), encoding="utf-8"
        )
        _git(root, "add", "-A")
    else:
        root, archive, seed = _base_git_repo(tmp_path)
        if case == "ampliada":
            archive.write_text(
                _line({**_record("obs-vieja", "vieja signal"), "nota": "ampliada"}),
                encoding="utf-8",
            )
        elif case == "cambia_de_mes":
            old = root / MOD.ARCHIVE_REL / "observations.2026-11.jsonl"
            new = root / MOD.ARCHIVE_REL / "observations.2026-12.jsonl"
            new.write_text(old.read_text(encoding="utf-8"), encoding="utf-8")
            old.unlink()
        else:
            archive.write_text(
                seed + _line(_record("obs-vieja", "vieja signal")), encoding="utf-8"
            )
        _git(root, "add", "-A")
        if case == "disco_sin_stage":
            archive.write_text(
                archive.read_text(encoding="utf-8")
                + _line(_record("obs-disco", "disco signal")),
                encoding="utf-8",
            )
    rc = _archive_staged(root, monkeypatch)
    assert rc == 0, f"archive state failed: {case}"
    if case == "fusion":
        assert merge_head


def test_216c_c20_colada_en_una_fusion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """Before: a merge already proves its incoming lesson; During: add a new manual lesson; After: only it fails."""
    root, archive = _fusion_repo(tmp_path)
    archive.write_text(
        archive.read_text(encoding="utf-8")
        + _line(_record("obs-colada", "colada signal")),
        encoding="utf-8",
    )
    _git(root, "add", "-A")
    rc = _archive_staged(root, monkeypatch)
    captured = capsys.readouterr()
    salida = captured.out + captured.err
    assert rc == 4, salida
    assert "obs-colada" in salida
    assert "obs-rama" not in salida


@pytest.mark.parametrize("case", ["archive_roto", "sin_git", "viva_rota", "subcarpeta"])
def test_216c_c21_sin_medir_no_es_verde(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Before: archive provenance cannot be fully measured; During: run the guard; After: the declared rc is returned."""
    if case == "sin_git":
        root = tmp_path / "without-git"
        root.mkdir()
        expected = 1
    else:
        root, archive, seed = _base_git_repo(tmp_path)
        if case == "archive_roto":
            archive.write_text(seed + "{roto\n", encoding="utf-8")
            _git(root, "add", "-A")
            expected = 1
        else:
            archive.write_text(
                seed + _line(_record("obs-mala", "mala signal")), encoding="utf-8"
            )
            _git(root, "add", "-A")
            _live(root, "{roto\n")
            if case == "viva_rota":
                expected = 4
            else:
                root = root / "subdir"
                root.mkdir()
                expected = 4
    rc = _archive_staged(root, monkeypatch)
    assert rc == expected, f"measurement case failed: {case}"


def test_216c_c21_separador_dentro_de_un_texto(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """Before: a signal contains U+2028; During: archive and live use UTF-8 JSON; After: the origin passes."""
    root, archive, seed = _base_git_repo(tmp_path)
    record = _record("obs-u2028", "antes\u2028despues")
    content = json.dumps(record, ensure_ascii=False) + "\n"
    archive.write_text(seed + content, encoding="utf-8")
    _live(root, content)
    _git(root, "add", "-A")
    rc = _archive_staged(root, monkeypatch)
    captured = capsys.readouterr()
    assert rc == 0, f"separator case failed: {captured.out}{captured.err}"


@pytest.mark.parametrize(
    ("tool_name", "fields", "manual"),
    [
        ("Write", {"content": "alpha signal"}, False),
        ("Edit", {"old_string": "old", "new_string": "alpha signal"}, False),
        (
            "MultiEdit",
            {"edits": [{"old_string": "old", "new_string": "alpha signal"}]},
            False,
        ),
        ("Edit", {"old_string": "old", "new_string": ""}, True),
    ],
)
def test_216c_c01_emitido_vale(mundo, monkeypatch, capsys, tool_name, fields, manual):
    """Before: a supported write envelope exists; During: emit and check it; After: both succeed."""
    path = mundo["destino"] / "target.md"
    if tool_name != "Write":
        path.write_text("old", encoding="utf-8")
    tool_input = _tool_input(path, tool_name, fields)
    request_path, request = _solicitud(mundo, tool_name, tool_input, manual=manual)
    rc, salida = _emite(mundo, capsys, request_path)
    assert rc == 0, salida
    receipt_path, receipt = _receipt(mundo)
    assert set(MOD.REQUIRED_FIELDS) <= set(receipt)
    ledger = (receipt_path.parent / MOD.LEDGER_NAME).read_text(encoding="utf-8")
    assert any(
        line
        and json.loads(line).get("id") == receipt["id"]
        and json.loads(line).get("sha256")
        == hashlib.sha256(receipt_path.read_bytes()).hexdigest()
        for line in ledger.splitlines()
    )
    rc, salida = _comprueba(mundo, monkeypatch, capsys, request)
    assert rc == 0, salida


@pytest.mark.parametrize(
    "campo",
    [
        "id",
        "emisor",
        "emision",
        "caducidad",
        "ticket",
        "session_id",
        "file_path",
        "tool_name",
        "tool_input_resumen",
        "contenido_sha256",
        "destino_antes",
        "inventario",
        "destinos",
        "decision",
        "vecinos",
        "human_approved",
        "pasos",
    ],
)
def test_216c_c02_campo_obligatorio(mundo, monkeypatch, capsys, campo):
    """Before: a valid receipt exists; During: remove one field; After: check rejects it."""
    request_path, request = _solicitud(mundo)
    rc, salida = _emite(mundo, capsys, request_path)
    assert rc == 0, salida
    receipt_path, _receipt_data = _receipt(mundo)
    _reescribe(mundo, receipt_path, lambda receipt: receipt.pop(campo, None))
    rc, salida = _comprueba(mundo, monkeypatch, capsys, request)
    assert rc == 4, salida
    assert campo in MOD.REQUIRED_FIELDS
    assert f"falta campo obligatorio: {campo}" in salida


@pytest.mark.parametrize("decision", ["nueva", "fusion", "descartada", "quizas"])
def test_216c_c03_decision(mundo, monkeypatch, capsys, decision):
    """Before: a decision is selected; During: emit and inspect it; After: only three values pass."""
    request_path, request = _solicitud(mundo, decision=decision)
    if decision != "quizas":
        rc, salida = _emite(mundo, capsys, request_path)
        assert rc == 0, salida
        rc, salida = _comprueba(mundo, monkeypatch, capsys, request)
        assert rc == 0, salida
        return
    rc, salida = _emite(mundo, capsys, request_path)
    assert rc == 4, salida
    assert len(_recibos(mundo)) == 0
    receipt_path = _semilla_recibo(mundo, request)
    _reescribe(mundo, receipt_path, lambda receipt: receipt.update(decision="quizas"))
    rc, salida = _comprueba(mundo, monkeypatch, capsys, request)
    assert rc == 4, salida


@pytest.mark.parametrize(
    "case",
    [
        "write_content",
        "edit_old_string",
        "edit_new_string",
        "multiedit_new_string",
        "edit_replace_all",
        "multiedit_replace_all",
        "write_receipt_edit_envelope",
    ],
)
def test_216c_c04_contenido_distinto(mundo, monkeypatch, capsys, case):
    """Before: a receipt matches one envelope; During: alter content; After: check rejects it."""
    path = mundo["destino"] / "target.md"
    if case == "write_content":
        emitted = _tool_input(path, "Write", {"content": "alpha signal"})
        checked = _tool_input(path, "Write", {"content": "alpha signaL"})
    elif case == "edit_old_string":
        path.write_text("old", encoding="utf-8")
        emitted = _tool_input(
            path, "Edit", {"old_string": "old", "new_string": "alpha signal"}
        )
        checked = _tool_input(
            path, "Edit", {"old_string": "OLD", "new_string": "alpha signal"}
        )
    elif case == "edit_new_string":
        path.write_text("old", encoding="utf-8")
        emitted = _tool_input(
            path, "Edit", {"old_string": "old", "new_string": "alpha signal"}
        )
        checked = _tool_input(
            path, "Edit", {"old_string": "old", "new_string": "beta signal"}
        )
    elif case == "multiedit_new_string":
        path.write_text("old", encoding="utf-8")
        emitted = _tool_input(
            path,
            "MultiEdit",
            {"edits": [{"old_string": "old", "new_string": "alpha signal"}]},
        )
        checked = _tool_input(
            path,
            "MultiEdit",
            {"edits": [{"old_string": "old", "new_string": "beta signal"}]},
        )
    elif case == "edit_replace_all":
        path.write_text("old", encoding="utf-8")
        emitted = _tool_input(
            path,
            "Edit",
            {"old_string": "old", "new_string": "alpha signal", "replace_all": False},
        )
        checked = _tool_input(
            path,
            "Edit",
            {"old_string": "old", "new_string": "alpha signal", "replace_all": True},
        )
    elif case == "multiedit_replace_all":
        path.write_text("old", encoding="utf-8")
        emitted = _tool_input(
            path,
            "MultiEdit",
            {
                "edits": [
                    {
                        "old_string": "old",
                        "new_string": "alpha signal",
                        "replace_all": False,
                    }
                ]
            },
        )
        checked = _tool_input(
            path,
            "MultiEdit",
            {
                "edits": [
                    {
                        "old_string": "old",
                        "new_string": "alpha signal",
                        "replace_all": True,
                    }
                ]
            },
        )
    else:
        emitted = _tool_input(path, "Write", {"content": "alpha signal"})
        checked = _tool_input(
            path, "Edit", {"old_string": "old", "new_string": "alpha signal"}
        )
    request_path, _request_data = _solicitud(
        mundo, emitted["file_path"] and emitted_tool_name(emitted), emitted
    )
    rc, salida = _emite(mundo, capsys, request_path)
    assert rc == 0, salida
    request = json.loads(request_path.read_text(encoding="utf-8"))
    request["tool_name"] = (
        "Edit" if case == "write_receipt_edit_envelope" else request["tool_name"]
    )
    request["tool_input"] = checked
    rc, salida = _comprueba(mundo, monkeypatch, capsys, request)
    assert rc == 4, salida
    if case == "write_receipt_edit_envelope":
        assert "tool_name no coincide" in salida


def emitted_tool_name(tool_input: dict) -> str:
    """Return the tool name encoded by a test input's explicit marker."""
    return (
        "Write"
        if "content" in tool_input
        else "Edit"
        if "old_string" in tool_input
        else "MultiEdit"
    )


@pytest.mark.parametrize(
    "case", ["emit_default_check_false", "emit_false_check_default"]
)
def test_216c_c04_replace_all_ausente_es_false(mundo, monkeypatch, capsys, case):
    """Before: replace_all may be absent; During: compare it with false; After: both checks pass."""
    path = mundo["destino"] / "target.md"
    path.write_text("old", encoding="utf-8")
    fields = {"old_string": "old", "new_string": "alpha signal"}
    if case == "emit_default_check_false":
        emitted = _tool_input(path, "Edit", fields)
        checked = _tool_input(path, "Edit", {**fields, "replace_all": False})
    else:
        emitted = _tool_input(path, "Edit", {**fields, "replace_all": False})
        checked = _tool_input(path, "Edit", fields)
    request_path, request = _solicitud(mundo, "Edit", emitted)
    rc, salida = _emite(mundo, capsys, request_path)
    assert rc == 0, salida
    request["tool_input"] = checked
    rc, salida = _comprueba(mundo, monkeypatch, capsys, request)
    assert rc == 0, salida


@pytest.mark.parametrize("case", ["absent_then_exists", "changed_existing"])
def test_216c_c05_consumido(mundo, monkeypatch, capsys, case):
    """Before: destination bytes are measured; During: consume the receipt; After: check rejects it."""
    path = mundo["destino"] / "target.md"
    if case == "absent_then_exists":
        request_path, request = _solicitud(
            mundo, tool_input=_tool_input(path, "Write", {"content": "alpha signal"})
        )
    else:
        path.write_text("old", encoding="utf-8")
        request_path, request = _solicitud(
            mundo,
            "Edit",
            _tool_input(
                path, "Edit", {"old_string": "old", "new_string": "alpha signal"}
            ),
        )
    rc, salida = _emite(mundo, capsys, request_path)
    assert rc == 0, salida
    path.write_text("changed", encoding="utf-8")
    rc, salida = _comprueba(mundo, monkeypatch, capsys, request)
    assert rc == 4, salida


@pytest.mark.parametrize("case", ["expired", "future", "too_long"])
def test_216c_c05_plazo(mundo, monkeypatch, capsys, case):
    """Before: a receipt is emitted; During: alter its interval; After: invalid time is rejected."""
    request_path, request = _solicitud(mundo)
    rc, salida = _emite(mundo, capsys, request_path)
    assert rc == 0, salida
    receipt_path, _receipt_data = _receipt(mundo)
    now = datetime.now(timezone.utc)
    if case == "expired":
        emitted, expiry = now - timedelta(minutes=90), now - timedelta(minutes=30)
    elif case == "future":
        emitted, expiry = now + timedelta(minutes=10), now + timedelta(minutes=40)
    else:
        emitted, expiry = (
            now - timedelta(minutes=1),
            now + MOD.LIFETIME + timedelta(hours=1),
        )
    _reescribe(
        mundo,
        receipt_path,
        lambda receipt: receipt.update(
            emision=emitted.isoformat(), caducidad=expiry.isoformat()
        ),
    )
    rc, salida = _comprueba(mundo, monkeypatch, capsys, request)
    assert rc == 4, salida


def test_216c_c05_comprobar_no_gasta(mundo, monkeypatch, capsys):
    """Before: a valid receipt exists; During: check it twice; After: bytes are unchanged."""
    request_path, request = _solicitud(mundo)
    rc, salida = _emite(mundo, capsys, request_path)
    assert rc == 0, salida
    before = _snapshot(mundo["tmp"])
    primera, salida = _comprueba(mundo, monkeypatch, capsys, request)
    segunda, salida = _comprueba(mundo, monkeypatch, capsys, request)
    assert (primera, segunda) == (0, 0), salida
    assert _snapshot(mundo["tmp"]) == before


@pytest.mark.parametrize(
    "case", ["no_ledger", "other_id_same_hash", "own_id_other_hash"]
)
def test_216c_c06_hecho_a_mano(mundo, monkeypatch, capsys, case):
    """Before: a receipt file exists; During: falsify its provenance; After: check rejects it."""
    request_path, request = _solicitud(mundo)
    rc, salida = _emite(mundo, capsys, request_path)
    assert rc == 0, salida
    receipt_path, receipt = _receipt(mundo)
    ledger = receipt_path.parent / MOD.LEDGER_NAME
    if case == "no_ledger":
        ledger.unlink()
    else:
        digest = hashlib.sha256(receipt_path.read_bytes()).hexdigest()
        record = {
            "id": "otro-id" if case == "other_id_same_hash" else receipt["id"],
            "sha256": digest if case == "other_id_same_hash" else "0" * 64,
        }
        ledger.write_text(MOD._canonical_json(record).decode() + "\n", encoding="utf-8")
    rc, salida = _comprueba(mundo, monkeypatch, capsys, request)
    assert rc == 4, salida


@pytest.mark.parametrize(
    "surface",
    ["motor_archive", "destino_archive", "backlog", "backlog_done", "memory_index"],
)
def test_216c_c07_superficie_quitada(mundo, monkeypatch, capsys, surface):
    """Before: inventory is complete; During: remove one inventory entry; After: check rejects it."""
    request_path, request = _solicitud(mundo)
    rc, salida = _emite(mundo, capsys, request_path)
    assert rc == 0, salida
    receipt_path, _receipt_data = _receipt(mundo)
    _reescribe(mundo, receipt_path, lambda receipt: receipt["inventario"].pop(surface))
    rc, salida = _comprueba(mundo, monkeypatch, capsys, request)
    assert rc == 4, salida
    assert surface in MOD.SURFACES


@pytest.mark.parametrize(
    "surface",
    ["motor_archive", "destino_archive", "backlog", "backlog_done", "memory_index"],
)
def test_216c_c07_superficie_ausente(mundo, monkeypatch, capsys, surface):
    """Before: one declared surface is absent; During: emit and check; After: absence is recorded."""
    paths = {
        "motor_archive": mundo["motor"] / MOD.ARCHIVE_REL,
        "destino_archive": mundo["destino"] / MOD.ARCHIVE_REL,
        "backlog": mundo["destino"] / ".agent/collaboration/backlog.md",
        "backlog_done": mundo["destino"]
        / ".agent/collaboration/_archive/backlog_done.md",
        "memory_index": mundo["destino"] / MOD.MEMORY_REL / "MEMORY.md",
    }
    target = paths[surface]
    if target.is_dir():
        for child in target.glob("*"):
            child.unlink()
    else:
        target.unlink()
    request_path, request = _solicitud(mundo)
    rc, salida = _emite(mundo, capsys, request_path)
    assert rc == 0, salida
    _receipt_path_value, receipt = _receipt(mundo)
    assert receipt["inventario"][surface]["estado"] == "ausente"
    assert receipt["inventario"][surface]["entradas"] == 0
    rc, salida = _comprueba(mundo, monkeypatch, capsys, request)
    assert rc == 0, salida


def test_216c_c07_cuenta_lo_que_lee(mundo, capsys):
    """Before: five readable surfaces exist; During: emit inventory; After: counts match reality."""
    request_path, _request = _solicitud(mundo)
    rc, salida = _emite(mundo, capsys, request_path)
    assert rc == 0, salida
    _receipt_path_value, receipt = _receipt(mundo)
    entradas = {
        surface: receipt["inventario"][surface]["entradas"] for surface in MOD.SURFACES
    }
    assert entradas == {
        "motor_archive": 1,
        "destino_archive": 2,
        "backlog": 1,
        "backlog_done": 1,
        "memory_index": 3,
    }, f"entradas: {entradas}"


@pytest.mark.parametrize(
    ("case", "manual"),
    [
        ("no_destination", False),
        ("no_destination", True),
        ("broken_destination_archive", False),
        ("broken_destination_archive", True),
        ("one_character", False),
        ("one_character", True),
    ],
)
def test_216c_c08_barrido_que_falla(mundo, capsys, case, manual):
    """Before: one scan failure is prepared; During: emit with or without manual mode; After: result is explicit."""
    root = mundo["destino"]
    if case == "no_destination":
        subprocess.run(["git", "init", "-q"], cwd=mundo["motor"], check=True)
        root = mundo["motor"]
        target = root / "target.md"
    elif case == "broken_destination_archive":
        broken = mundo["destino"] / MOD.ARCHIVE_REL / "observations.broken.jsonl"
        broken.write_text("{ roto\n", encoding="utf-8")
        target = mundo["destino"] / "target.md"
    else:
        target = mundo["destino"] / "target.md"
    fields = (
        {"content": "a"} if case == "one_character" else {"content": "alpha signal"}
    )
    request_path, _request = _solicitud(
        mundo, tool_input=_tool_input(target, "Write", fields), manual=manual
    )
    rc, salida = _emite(mundo, capsys, request_path, root=root)
    expected = 0 if manual else 1
    assert rc == expected, salida
    if not manual:
        assert len(_recibos_en(root)) == 0
    else:
        receipts = _recibos_en(root)
        assert len(receipts) == 1
        receipt_path = receipts[0]
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        assert "lectura_manual" in receipt
        assert receipt["inventario"]["destino_archive"]["estado"] == "manual"
        assert receipt_path.is_file()


def test_216c_c08_lectura_manual_de_mas(mundo, capsys):
    """Before: the scan is healthy; During: request unnecessary manual reading; After: it is omitted."""
    request_path, _request = _solicitud(mundo, manual=True)
    rc, salida = _emite(mundo, capsys, request_path)
    assert rc == 0, salida
    _receipt_path_value, receipt = _receipt(mundo)
    assert "lectura_manual" not in receipt


def test_216c_c08_destino_de_un_arbol_del_motor(mundo, capsys):
    """Before: a motor worktree has a declared pair; During: emit from it; After: inventory uses destino."""
    config = mundo["motor"] / ".agent/config"
    config.mkdir(parents=True)
    (config / "motor_workspace.txt").write_text("destino\n", encoding="utf-8")
    (mundo["motor"] / ".claude" / "settings.json").write_text("{}\n", encoding="utf-8")
    (mundo["motor"] / "README.md").write_text("fixture\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=mundo["motor"], check=True)
    for relative in (
        "README.md",
        ".agent/config/motor_workspace.txt",
        ".claude/settings.json",
    ):
        blob = subprocess.run(
            ["git", "hash-object", "-w", relative],
            cwd=mundo["motor"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        subprocess.run(
            [
                "git",
                "update-index",
                "--add",
                "--cacheinfo",
                f"100644,{blob},{relative}",
            ],
            cwd=mundo["motor"],
            check=True,
        )
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Builder",
            "-c",
            "user.email=builder@example.invalid",
            "commit",
            "-m",
            "fixture",
        ],
        cwd=mundo["motor"],
        check=True,
        capture_output=True,
    )
    arbol = mundo["tmp"] / "arbol"
    subprocess.run(
        ["git", "worktree", "add", "-q", str(arbol), "HEAD"],
        cwd=mundo["motor"],
        check=True,
    )
    target = arbol / "target.md"
    request_path, _request = _solicitud(
        mundo, tool_input=_tool_input(target, "Write", {"content": "alpha signal"})
    )
    rc, salida = _emite(mundo, capsys, request_path, root=arbol)
    assert rc == 0, salida
    receipt_path = _recibos_en(arbol)[0]
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    actual = Path(receipt["inventario"]["destino_archive"]["ruta"])
    assert actual == mundo["destino"] / MOD.ARCHIVE_REL, actual


def test_216c_c09_cada_constante_una_vez():
    """Before: the module source is available; During: count AST assignments; After: all constants occur once."""
    names = [
        "MOTOR_ROOT",
        "RECEIPTS_REL",
        "LEDGER_NAME",
        "LIFETIME",
        "EMITTER",
        "DECISIONS",
        "SURFACES",
        "SURFACE_STATES",
        "REQUIRED_FIELDS",
        "STEPS_BEFORE",
        "STEPS_AFTER",
        "STEP_STATES",
        "MEMORY_REL",
        "ARCHIVE_REL",
        "INCOMING",
    ]
    tree = ast.parse(
        (REPO / "scripts/check_memory_admission.py").read_text(encoding="utf-8")
    )
    counts = {name: 0 for name in names}
    for node in ast.walk(tree):
        targets = (
            node.targets
            if isinstance(node, ast.Assign)
            else [node.target]
            if isinstance(node, ast.AnnAssign)
            else []
        )
        for target in targets:
            if isinstance(target, ast.Name) and target.id in counts:
                counts[target.id] += 1
    assert counts["LEDGER_NAME"] == 1, f"LEDGER_NAME: {counts}"
    assert counts == {name: 1 for name in names}


def test_216c_c10_gancho_y_politica():
    """Before: hook and denominator files are present; During: parse both; After: wiring is exact."""
    config = yaml.safe_load(
        (REPO / ".pre-commit-config.yaml").read_text(encoding="utf-8")
    )
    hooks = [
        hook
        for repo in config["repos"]
        for hook in repo.get("hooks", [])
        if hook.get("id") == "check-memory-admission"
    ]
    policy = yaml.safe_load(
        (REPO / "scripts/guard_denominator_policy.yaml").read_text(encoding="utf-8")
    )
    declaration = policy["guards"]["scripts/check_memory_admission.py"]
    assert len(hooks) == 1
    hook = hooks[0]
    assert hook["always_run"] is True
    assert hook["pass_filenames"] is False
    assert hook["stages"] == ["pre-commit"]
    assert hook["entry"].endswith("scripts/check_memory_admission.py --archive-staged")
    assert declaration["clase"] == "external_targets"
    assert declaration["skip_explicito"] == "no"


@pytest.mark.parametrize("case", ["route", "session", "ticket"])
def test_216c_c16_otra_ruta_sesion_o_ticket(mundo, monkeypatch, capsys, case):
    """Before: a valid receipt exists; During: change route, session, or ticket; After: check rejects it."""
    path = mundo["destino"] / "target.md"
    request_path, request = _solicitud(
        mundo, tool_input=_tool_input(path, "Write", {"content": "alpha signal"})
    )
    rc, salida = _emite(mundo, capsys, request_path)
    assert rc == 0, salida
    if case == "route":
        other = mundo["destino"] / "other.md"
        receipt_path, receipt = _receipt(mundo)
        copied = MOD._receipt_path(mundo["destino"], other)
        copied.write_bytes(receipt_path.read_bytes())
        digest = hashlib.sha256(copied.read_bytes()).hexdigest()
        with (copied.parent / MOD.LEDGER_NAME).open("a", encoding="utf-8") as handle:
            handle.write(
                MOD._canonical_json({"id": receipt["id"], "sha256": digest}).decode()
                + "\n"
            )
        request["tool_input"] = _tool_input(other, "Write", {"content": "alpha signal"})
    elif case == "session":
        request["session_id"] = "sesion-otra"
    else:
        (mundo["destino"] / ".agent/collaboration/STATE.md").write_text(
            "ACTIVE_TICKET: WOT-2026-999z\nSTATUS: IN_PROGRESS\n", encoding="utf-8"
        )
    if case == "session":
        raw = json.dumps(_sobre(request, "sesion-otra")).encode("utf-8")
        monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(raw)))
        rc = MOD.main(["--check", "--repo-root", str(mundo["destino"])])
        captured = capsys.readouterr()
        salida = captured.out + captured.err
    else:
        rc, salida = _comprueba(mundo, monkeypatch, capsys, request)
    assert rc == 4, salida


@pytest.mark.parametrize(
    "case", ["missing_state", "state_without_ticket", "invalid_utf8"]
)
def test_216c_c16_sin_ticket(mundo, capsys, case):
    """Before: ticket metadata varies; During: emit; After: absent ticket is named safely."""
    state = mundo["destino"] / ".agent/collaboration/STATE.md"
    if case == "missing_state":
        state.unlink()
    elif case == "state_without_ticket":
        state.write_text("STATUS: IN_PROGRESS\n", encoding="utf-8")
    else:
        state.write_bytes(b"\xff\xfe")
    request_path, _request = _solicitud(mundo)
    rc, salida = _emite(mundo, capsys, request_path)
    expected = 1 if case == "invalid_utf8" else 0
    assert rc == expected, salida
    if expected == 0:
        _receipt_path_value, receipt = _receipt(mundo)
        assert receipt["ticket"] == "sin-ticket"
    else:
        assert len(_recibos(mundo)) == 0


def test_216c_c16_sin_sesion(mundo, capsys):
    """Before: no session identifier is available; During: emit; After: no receipt is created."""
    mundo["monkeypatch"].delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    request_path, _request = _solicitud(mundo)
    rc, salida = _emite(mundo, capsys, request_path)
    assert rc == 4, salida
    assert len(_recibos(mundo)) == 0


@pytest.mark.parametrize(
    "case",
    [
        "emit_strict_pending",
        "emit_human_false",
        "check_strict_pending",
        "check_human_false",
    ],
)
def test_216c_c17_pasos_y_aprobacion(mundo, monkeypatch, capsys, case):
    """Before: admission metadata is varied; During: emit or check it; After: invalid metadata rejects."""
    if case == "emit_strict_pending":
        steps = _steps(strict_antes={"estado": "pendiente", "motivo": "later"})
        request_path, _request = _solicitud(mundo, pasos=steps)
        rc, salida = _emite(mundo, capsys, request_path)
        assert rc == 4, salida
        assert len(_recibos(mundo)) == 0
        return
    if case == "emit_human_false":
        request_path, _request = _solicitud(mundo, human_approved=False)
        rc, salida = _emite(mundo, capsys, request_path)
        assert rc == 4, salida
        assert len(_recibos(mundo)) == 0
        return
    request_path, request = _solicitud(mundo)
    rc, salida = _emite(mundo, capsys, request_path)
    assert rc == 0, salida
    receipt_path, _receipt_data = _receipt(mundo)
    if case == "check_strict_pending":
        _reescribe(
            mundo,
            receipt_path,
            lambda receipt: receipt["pasos"].update(
                strict_antes={"estado": "pendiente", "motivo": "later"}
            ),
        )
    else:
        _reescribe(
            mundo, receipt_path, lambda receipt: receipt.update(human_approved=False)
        )
    rc, salida = _comprueba(mundo, monkeypatch, capsys, request)
    assert rc == 4, salida


def test_216c_c17_privada_sin_aprobacion(mundo, monkeypatch, capsys):
    """Before: private memory has false approval; During: emit and check; After: private mode accepts it."""
    path = mundo["config"] / "projects/p/memory/x.md"
    request_path, request = _solicitud(
        mundo,
        tool_input=_tool_input(path, "Write", {"content": "alpha signal"}),
        human_approved=False,
    )
    rc, salida = _emite(mundo, capsys, request_path)
    assert rc == 0, salida
    rc, salida = _comprueba(mundo, monkeypatch, capsys, request)
    assert rc == 0, salida
