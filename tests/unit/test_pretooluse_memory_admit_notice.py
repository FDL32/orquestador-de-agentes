"""Behavioral tests for WOT-2026-216b's preventive memory notice hook."""

from __future__ import annotations

import ast
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[2]
MODULE_PATH = ROOT / ".agent" / "hooks" / "pretooluse_memory_admit_notice.py"
NOTICE_PROMPT = "prompts/memory_upload.md"


def _load_module() -> Any:
    """Load the real hook module from this repository.

    Before: the test needs the implementation at its repository path.
    During: importlib executes that file under a private test name.
    After: the loaded module object is returned without changing sys.path.
    """
    spec = importlib.util.spec_from_file_location("memory_admit_notice", MODULE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MODULE = _load_module()


@pytest.fixture(autouse=True)
def entorno(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """Isolate home, Claude configuration, roots, and current directory.

    Before: the process may have real environment and working-directory state.
    During: all test destinations are made below tmp_path and cwd is neutral.
    After: environment and cwd are restored by pytest's fixture machinery.
    """
    casa = tmp_path / "casa"
    config = casa / ".claude"
    repo_root = tmp_path / "repo"
    raiz_a = tmp_path / "portable-a"
    raiz_b = tmp_path / "portable-b"
    neutral = tmp_path / "neutral"
    for path in (casa, config, repo_root, raiz_a, raiz_b, neutral):
        path.mkdir(parents=True)
    monkeypatch.setenv("USERPROFILE", str(casa))
    monkeypatch.setenv("HOME", str(casa))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    monkeypatch.chdir(neutral)
    return {
        "casa": casa,
        "config": config,
        "repo": repo_root,
        "a": raiz_a,
        "b": raiz_b,
        "neutral": neutral,
    }


@pytest.fixture
def enlaza() -> Any:
    """Create and safely remove one directory junction or symlink.

    Before: enlace and destino are existing or intended directory paths.
    During: the platform-native directory link is created and yielded.
    After: only the link itself is removed, never its target contents.
    """
    links: list[Path] = []

    def create(enlace: Path, destino: Path) -> Path:
        if os.name == "nt":
            result = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(enlace), str(destino)],
                capture_output=True,
                text=True,
                check=False,
            )
            assert result.returncode == 0, result.stderr
        else:
            enlace.symlink_to(destino, target_is_directory=True)
        links.append(enlace)
        return enlace

    yield create
    for link in reversed(links):
        if os.name == "nt":
            os.rmdir(link)
        else:
            link.unlink()


def sobre(
    tool: str, ruta: object, con_cwd: bool = True, **mas: object
) -> dict[str, object]:
    """Build the measured PreToolUse envelope shape.

    Before: a tool name, route, and optional envelope overrides are supplied.
    During: the standard session, cwd, transcript, and tool input are formed.
    After: a JSON-compatible complete envelope is returned.
    """
    if tool == "Write":
        tool_input: dict[str, object] = {"file_path": ruta, "content": ""}
    elif tool == "Edit":
        tool_input = {
            "file_path": ruta,
            "old_string": "a",
            "new_string": "b",
        }
    else:
        tool_input = {
            "file_path": ruta,
            "edits": [{"old_string": "a", "new_string": "b"}],
        }
    payload: dict[str, object] = {
        "session_id": "session-216b",
        "transcript_path": str(
            Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
            / "projects"
            / "proy-a"
            / "x.jsonl"
        ),
        "tool_name": tool,
        "tool_input": tool_input,
    }
    if con_cwd:
        payload["cwd"] = mas.pop("cwd", str(Path.cwd()))
    payload.update(mas)
    return payload


def destino(kind: str, entorno: dict[str, Path]) -> Path:
    """Return one covered destination for the parameterized tests.

    Before: kind names private memory, live portable memory, or its archive.
    During: the destination is built under the isolated test roots.
    After: one absolute path is returned without touching real memory.
    """
    if kind == "private":
        return entorno["config"] / "projects" / "proy-a" / "memory" / "lesson.md"
    if kind.startswith("observations"):
        return (
            entorno[kind[-1]] / ".agent" / "runtime" / "memory" / "observations.jsonl"
        )
    return (
        entorno[kind[-1]]
        / ".agent"
        / "runtime"
        / "memory"
        / "archive"
        / "observations.2026-12.jsonl"
    )


def pon_recibo(repo_root: Path, ruta: Path) -> Path:
    """Write a matching receipt using the route hash independently.

    Before: repo_root owns the temporary receipt tree and ruta is a file path.
    During: the normalized route is hashed and written in UTF-8 JSON.
    After: the receipt path is returned without calling the implementation.
    """
    normalized = ruta.resolve(strict=False)
    digest = hashlib.sha256(str(normalized).encode("utf-8")).hexdigest()[:16]
    receipt = (
        repo_root / ".agent" / "runtime" / "memory" / "receipts" / f"{digest}.json"
    )
    receipt.parent.mkdir(parents=True, exist_ok=True)
    receipt.write_text(json.dumps({"file_path": str(normalized)}), encoding="utf-8")
    return receipt


def emite_recibo(
    repo_root: Path,
    payload: dict[str, object],
    *,
    cwd: Path,
    force_root: bool,
) -> Path:
    """Emit a real receipt for one isolated hook envelope.

    Before: an isolated root and complete PreToolUse payload are available.
    During: the public admission program emits a receipt in a subprocess.
    After: the receipt path for the normalized route is returned.
    """
    tool_input = payload["tool_input"]
    assert isinstance(tool_input, dict)
    solicitud = {
        "tool_name": payload["tool_name"],
        "tool_input": tool_input,
        "destinos": ["test"],
        "decision": "nueva",
        "vecinos": [],
        "human_approved": True,
        "pasos": {
            name: {"estado": "hecho", "motivo": "test"}
            for name in (
                "destino_declarado",
                "strict_antes",
                "sidecar_027j",
                "confirmacion_humana",
                "strict_despues",
                "promocion_curada",
                "commit",
                "check_promotion",
            )
        },
        "lectura_manual": {"motivo": "prueba aislada"},
    }
    solicitud_path = repo_root / "solicitud-emision.json"
    solicitud_path.write_text(json.dumps(solicitud), encoding="utf-8")
    command = [
        sys.executable,
        "-B",
        str(ROOT / "scripts" / "check_memory_admission.py"),
        "--emit",
        "--solicitud",
        str(solicitud_path),
    ]
    if force_root:
        command.extend(("--repo-root", str(repo_root)))
    command.extend(("--session-id", str(payload["session_id"])))
    result = subprocess.run(
        command,
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    marker = "recibo emitido "
    assert marker in result.stdout, result.stdout
    receipt = Path(result.stdout.split(marker, 1)[1].strip())
    assert receipt.is_file(), receipt
    return receipt


def ejecuta(
    data: bytes, cwd: Path, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[bytes]:
    """Execute the hook in a separate Python process.

    Before: data is the stdin envelope and cwd is an isolated repository.
    During: sys.executable runs the real module with byte-preserving pipes.
    After: return code, stdout, and stderr are available to the caller.
    """
    process_env = os.environ.copy()
    if env:
        process_env.update(env)
    return subprocess.run(
        [sys.executable, "-B", str(MODULE_PATH)],
        input=data,
        cwd=cwd,
        env=process_env,
        capture_output=True,
        check=False,
    )


def payload_bytes(payload: dict[str, object]) -> bytes:
    """Encode an envelope compactly for direct hook invocation.

    Before: payload is a JSON-compatible test envelope.
    During: json.dumps serializes it without platform-specific formatting.
    After: UTF-8 bytes suitable for notice_for_payload are returned.
    """
    return json.dumps(payload).encode("utf-8")


@pytest.mark.parametrize(
    "tool", ["Write", "Edit", "MultiEdit"], ids=["write", "edit", "multiedit"]
)
@pytest.mark.parametrize(
    "kind",
    ["private", "observations-a", "observations-b", "archive-a", "archive-b"],
    ids=["private", "observations-a", "observations-b", "archive-a", "archive-b"],
)
def test_216b_b03_covered_destinations_warn(
    tool: str, kind: str, entorno: dict[str, Path]
) -> None:
    """b-03: each covered destination and tool emits the procedure notice.

    Before: one uncovered destination is selected for one supported tool.
    During: the real notice function receives the complete envelope.
    After: a single notice names the canonical upload procedure.
    """
    ruta = destino(kind, entorno)
    data = sobre(tool, str(ruta))
    result = MODULE.notice_for_payload(payload_bytes(data), entorno["repo"])
    assert result is not None and NOTICE_PROMPT in result


def test_216b_b03_multiedit_two_routes_has_one_notice(entorno: dict[str, Path]) -> None:
    """b-03: MultiEdit with two covered routes emits one notice.

    Before: both edit entries target covered portable observations.
    During: the real hook evaluates the complete MultiEdit envelope.
    After: exactly one notice text is returned.
    """
    first = destino("observations-a", entorno)
    second = destino("archive-b", entorno)
    data = sobre(
        "MultiEdit",
        None,
        tool_input={"edits": [{"file_path": str(first)}, {"file_path": str(second)}]},
    )
    assert MODULE.notice_for_payload(payload_bytes(data), entorno["repo"]) == (
        MODULE.NOTICE
    )


@pytest.mark.parametrize(
    "tool_input",
    [
        {"tool": "Read", "file_path": "observations.jsonl"},
        {"tool": "NotebookEdit", "file_path": "observations.jsonl"},
        {"tool": "Write", "file_path": ".agent/runtime/memory/topics.md"},
        {"tool": "Write", "file_path": ".agent/runtime/memory/archive/notas.jsonl"},
        {"tool": "Write", "file_path": "x.agent/runtime/memory/observations.jsonl"},
        {"tool": "Write", "file_path": ".agent/runtime/memory/observations.jsonl.bak"},
    ],
    ids=["read", "notebook-edit", "topics", "archive-notas", "x-agent", "backup"],
)
def test_216b_b03_controls_are_silent(
    tool_input: dict[str, str], entorno: dict[str, Path]
) -> None:
    """b-03: unsupported tools and nearby files stay silent.

    Before: a control envelope points at a non-covered location or tool.
    During: the real route classifier evaluates the envelope.
    After: no notice is returned.
    """
    tool = tool_input["tool"]
    route = tool_input["file_path"]
    tool_payload = {key: value for key, value in tool_input.items() if key != "tool"}
    if route in {"observations.jsonl"}:
        route = str(entorno["a"] / ".agent" / "runtime" / "memory" / route)
        tool_payload["file_path"] = route
    assert (
        MODULE.notice_for_payload(
            payload_bytes(
                sobre(
                    tool,
                    route,
                    cwd=str(entorno["neutral"]),
                    tool_input=tool_payload,
                )
            ),
            entorno["repo"],
        )
        is None
    )
    covered = entorno["a"] / ".agent" / "runtime" / "memory" / "observations.jsonl"
    assert (
        MODULE.notice_for_payload(
            payload_bytes(sobre("Write", str(covered))), entorno["repo"]
        )
        is not None
    )


@pytest.mark.parametrize(
    "tool", ["Write", "Edit", "MultiEdit"], ids=["write", "edit", "multiedit"]
)
@pytest.mark.parametrize(
    "kind",
    ["private", "observations-a", "observations-b", "archive-a", "archive-b"],
    ids=["private", "observations-a", "observations-b", "archive-a", "archive-b"],
)
def test_216b_b04_matching_receipt_is_silent(
    tool: str, kind: str, entorno: dict[str, Path]
) -> None:
    """b-04: a receipt for the exact normalized route suppresses the notice.

    Before: a supported tool targets portable observations.
    During: the independently written matching receipt is checked.
    After: the result is silent.
    """
    ruta = destino(kind, entorno)
    tool_data = sobre(tool, str(ruta))
    emite_recibo(entorno["repo"], tool_data, cwd=ROOT, force_root=True)
    assert MODULE.notice_for_payload(payload_bytes(tool_data), entorno["repo"]) is None


@pytest.mark.parametrize(
    "mutator",
    [
        "other_receipt",
        "different_file_path",
        "bad_json",
        "non_object",
        "missing_path",
        "relative",
        "two-edits-first-receipt",
    ],
    ids=[
        "other-receipt",
        "different-file-path",
        "bad-json",
        "non-object",
        "missing-path",
        "relative",
        "two-edits-first-receipt",
    ],
)
def test_216b_b04_invalid_receipt_controls_warn(
    mutator: str, entorno: dict[str, Path]
) -> None:
    """b-04: unrelated or malformed receipt controls do not suppress a notice.

    Before: a covered route is paired with one non-matching receipt condition.
    During: the same route is evaluated by the real receipt extension point.
    After: the route still emits the informative notice.
    """
    ruta = entorno["a"] / ".agent" / "runtime" / "memory" / "observations.jsonl"
    if mutator == "other_receipt":
        pon_recibo(entorno["repo"], ruta.with_name("other.jsonl"))
    elif mutator == "different_file_path":
        receipt = pon_recibo(entorno["repo"], ruta)
        receipt.write_text(
            json.dumps({"file_path": str(ruta.with_name("other.jsonl"))}),
            encoding="utf-8",
        )
    elif mutator == "bad_json":
        receipt = pon_recibo(entorno["repo"], ruta)
        receipt.write_text("{", encoding="utf-8")
    elif mutator == "non_object":
        receipt = pon_recibo(entorno["repo"], ruta)
        receipt.write_text("[]", encoding="utf-8")
    elif mutator == "missing_path":
        receipt = pon_recibo(entorno["repo"], ruta)
        receipt.write_text("{}", encoding="utf-8")
    elif mutator == "two-edits-first-receipt":
        first = ruta
        second = entorno["b"] / ".agent" / "runtime" / "memory" / "observations.jsonl"
        pon_recibo(entorno["repo"], first)
        data = sobre(
            "MultiEdit",
            None,
            tool_input={
                "edits": [{"file_path": str(first)}, {"file_path": str(second)}]
            },
        )
        assert (
            MODULE.notice_for_payload(payload_bytes(data), entorno["repo"]) is not None
        )
        return
    else:
        receipt = pon_recibo(entorno["repo"], ruta)
        receipt.write_text(
            json.dumps({"file_path": "observations.jsonl"}), encoding="utf-8"
        )
        ruta.parent.mkdir(parents=True, exist_ok=True)
        with pytest.MonkeyPatch.context() as patch:
            patch.chdir(ruta.parent)
            assert (
                MODULE.notice_for_payload(
                    payload_bytes(
                        sobre(
                            "Write",
                            str(ruta),
                            cwd=str(ruta.parent),
                        )
                    ),
                    entorno["repo"],
                )
                is not None
            )
        return
    assert (
        MODULE.notice_for_payload(
            payload_bytes(sobre("Write", str(ruta))), entorno["repo"]
        )
        is not None
    )


@pytest.mark.parametrize(
    "tool", ["Write", "Edit", "MultiEdit"], ids=["write", "edit", "multiedit"]
)
def test_216b_b04_receipt_extension_gets_complete_envelope(
    tool: str, entorno: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """b-04: the single receipt call receives root, route, and full envelope.

    Before: a covered route has no receipt and the implementation is instrumented.
    During: the named global extension point records its invocation.
    After: exactly one call carries the resolved route and original envelope.
    """
    ruta = entorno["a"] / ".agent" / "runtime" / "memory" / "observations.jsonl"
    data = sobre(tool, str(ruta))
    calls: list[tuple[Path, Path, dict]] = []

    def doble(repo_root: Path, file_path: Path, payload: dict) -> bool:
        calls.append((repo_root, file_path, payload))
        return False

    monkeypatch.setattr(MODULE, "receipt_present", doble)
    assert MODULE.notice_for_payload(payload_bytes(data), entorno["repo"]) is not None
    assert calls == [(entorno["repo"], ruta.resolve(strict=False), data)]


def test_216b_b04_receipt_exception_skips_to_next_edit(
    entorno: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """b-04: a receipt exception on one edit does not hide another edit.

    Before: the first edit raises from the receipt extension and the second is covered.
    During: the real loop isolates each receipt call.
    After: the second edit produces the single informational notice.
    """
    first = (
        entorno["a"] / ".agent" / "runtime" / "memory" / "observations.jsonl"
    ).resolve(strict=False)
    second = (
        entorno["b"] / ".agent" / "runtime" / "memory" / "observations.jsonl"
    ).resolve(strict=False)
    calls: list[Path] = []

    def doble(repo_root: Path, file_path: Path, payload: dict) -> bool:
        del repo_root, payload
        calls.append(file_path)
        if file_path == first:
            raise RuntimeError("forced")
        return False

    monkeypatch.setattr(MODULE, "receipt_present", doble)
    data = sobre(
        "MultiEdit",
        None,
        tool_input={"edits": [{"file_path": str(first)}, {"file_path": str(second)}]},
    )
    assert (
        MODULE.notice_for_payload(payload_bytes(data), entorno["repo"]) == MODULE.NOTICE
    )
    assert calls == [first.resolve(strict=False), second.resolve(strict=False)]


@pytest.mark.parametrize(
    "tool_input,expected",
    [
        (
            {
                "file_path": "uncovered.md",
                "edits": [{"file_path": "observations.jsonl"}],
            },
            None,
        ),
        (
            {"path": "uncovered.md", "edits": [{"file_path": "observations.jsonl"}]},
            None,
        ),
        ({"file_path": "", "path": "observations.jsonl"}, MODULE.NOTICE),
    ],
    ids=["file-path-wins", "path-wins", "empty-file-path-falls-through"],
)
def test_216b_b04_candidate_key_order(
    tool_input: dict[str, object], expected: str | None, entorno: dict[str, Path]
) -> None:
    """b-04: candidate key precedence is file_path, then path, then edits.

    Before: one envelope contains competing route spellings.
    During: the implementation applies its declared missing-key rule.
    After: only the expected route classification is returned.
    """
    absolute = entorno["a"] / ".agent" / "runtime" / "memory" / "observations.jsonl"
    prepared = json.loads(json.dumps(tool_input))
    for key in ("file_path", "path"):
        if prepared.get(key) == "observations.jsonl":
            prepared[key] = str(absolute)
    for edit in prepared.get("edits", []):
        if edit.get("file_path") == "observations.jsonl":
            edit["file_path"] = str(absolute)
    data = sobre("Write", None, tool_input=prepared)
    assert MODULE.notice_for_payload(payload_bytes(data), entorno["repo"]) == expected


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"not json",
        b"[1]",
        b'"x"',
        b'{"tool_name":"Write","cwd":".","tool_input":"x"}',
        b'{"tool_name":"Write","cwd":".","tool_input":[]}',
        b'{"tool_name":"Write","cwd":".","tool_input":{"file_path":4}}',
        b"\xff\xfe\xfa",
    ],
    ids=[
        "empty",
        "bad-json",
        "array",
        "string",
        "input-string",
        "input-list",
        "path-number",
        "not-utf8",
    ],
)
def test_216b_b05_malformed_processes_are_fail_open(
    data: bytes, entorno: dict[str, Path]
) -> None:
    """b-05: malformed envelopes always finish with zero and no output.

    Before: stdin contains one malformed or unsupported envelope.
    During: a separate Python process runs the actual hook entry point.
    After: rc is zero and both output streams are empty.
    """
    result = ejecuta(
        data, entorno["repo"], {"CLAUDE_CONFIG_DIR": str(entorno["config"])}
    )
    assert result.returncode == 0
    assert result.stdout == b""
    assert result.stderr == b""


@pytest.mark.parametrize(
    "symbol", ["notice_for_payload", "receipt_present"], ids=["notice", "receipt"]
)
def test_216b_b05_forced_exception_is_fail_open(
    symbol: str, entorno: dict[str, Path]
) -> None:
    """b-05: an exception in either extension path still returns zero.

    Before: a subprocess command replaces one hook function with a raiser.
    During: main reads a covered envelope and catches the forced failure.
    After: the subprocess returns zero with empty output.
    """
    ruta = entorno["a"] / ".agent" / "runtime" / "memory" / "observations.jsonl"
    encoded = payload_bytes(sobre("Write", str(ruta)))
    marker = entorno["repo"] / f"{symbol}.called"
    command = (
        "import importlib.util,sys; "
        "p=importlib.util.spec_from_file_location('m',sys.argv[1]); "
        "m=importlib.util.module_from_spec(p); p.loader.exec_module(m); "
        "setattr(m,"
        + repr(symbol)
        + ",lambda *args: (open(sys.argv[2],'w').write('called'), "
        "(_ for _ in ()).throw(RuntimeError()))[1]); "
        "raise SystemExit(m.main())"
    )
    result = subprocess.run(
        [sys.executable, "-B", "-c", command, str(MODULE_PATH), str(marker)],
        input=encoded,
        cwd=entorno["repo"],
        env={**os.environ, "CLAUDE_CONFIG_DIR": str(entorno["config"])},
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0 and result.stdout == b"" and result.stderr == b""
    assert marker.read_text(encoding="utf-8") == "called"
    normal = ejecuta(
        encoded, entorno["repo"], {"CLAUDE_CONFIG_DIR": str(entorno["config"])}
    )
    assert normal.returncode == 0 and json.loads(normal.stdout)["hookSpecificOutput"]


def test_216b_b05_notice_output_and_source_safety(entorno: dict[str, Path]) -> None:
    """b-05: an emitted notice uses only the allowed compact response.

    Before: a covered route has no receipt.
    During: the process output and source AST are inspected.
    After: one exact response object is emitted and no blocking response exists.
    """
    ruta = entorno["a"] / ".agent" / "runtime" / "memory" / "observations.jsonl"
    result = ejecuta(
        payload_bytes(sobre("Write", str(ruta))),
        entorno["repo"],
        {"CLAUDE_CONFIG_DIR": str(entorno["config"])},
    )
    assert result.returncode == 0 and result.stderr == b""
    output = json.loads(result.stdout)
    assert output == {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "additionalContext": MODULE.NOTICE,
        }
    }
    assert result.stdout.count(b"\n") == 1
    source = MODULE_PATH.read_text(encoding="utf-8")
    assert "deny" not in source and "permissionDecision" not in source
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Return):
            assert not (isinstance(node.value, ast.Constant) and node.value.value == 2)
        if isinstance(node, ast.Call) and node.args:
            function_name = (
                node.func.id
                if isinstance(node.func, ast.Name)
                else node.func.attr
                if isinstance(node.func, ast.Attribute)
                else None
            )
            assert not (
                function_name in {"exit", "_exit", "SystemExit"}
                and isinstance(node.args[0], ast.Constant)
                and node.args[0].value == 2
            )


def test_216b_b08_skill_is_thin_and_boundary_clean() -> None:
    """b-08: the skill points to the prompt without copying its contract.

    Before: the new skill and canonical prompt are read as plain text.
    During: frontmatter, prose, and boundary validation are inspected.
    After: the skill cites the prompt without forbidden metadata or sections.
    """
    skill = (ROOT / "skills" / "memory-admit" / "SKILL.md").read_text(encoding="utf-8")
    prose = skill.split("---", 2)[2]
    assert NOTICE_PROMPT in prose
    prompt_lines = (
        (ROOT / "prompts" / "memory_upload.md").read_text(encoding="utf-8").splitlines()
    )
    normalized_skill = {
        " ".join(line.lstrip("#").split()) for line in prose.splitlines()
    }
    prompt_titles = {
        " ".join(line.lstrip("#").split())
        for line in prompt_lines
        if line.startswith("#")
    }
    prompt_rows = {
        " ".join(line.split())
        for line in prompt_lines
        if line.lstrip().startswith("|")
        and set(line.replace("|", "").replace("-", "").replace(":", "").strip())
    }
    assert len(prompt_titles) > 5
    assert len(prompt_rows) > 5
    assert not prompt_titles.intersection(normalized_skill)
    assert not prompt_rows.intersection(normalized_skill)


def test_216b_b08_frontmatter_has_no_contract_aliases() -> None:
    """b-08: the skill frontmatter contains none of the forbidden aliases.

    Before: the skill frontmatter is isolated from its body.
    During: safe YAML parsing checks its declared metadata.
    After: source_prompt, source_of_truth, and cycle_phase are absent.
    """
    skill = (ROOT / "skills" / "memory-admit" / "SKILL.md").read_text(encoding="utf-8")
    frontmatter = skill.split("---", 2)[1]
    parsed = yaml.safe_load(frontmatter)
    assert all(
        key not in parsed for key in ("source_prompt", "source_of_truth", "cycle_phase")
    )


def test_216b_b08_distribution_boundary_process_is_clean() -> None:
    """b-08: the citation boundary checker accepts the thin skill.

    Before: the repository contains the new skill citation.
    During: the checker runs in a separate process from the repository root.
    After: the checker returns zero with no process failure.
    """
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "scripts/check_distribution_boundary.py",
            "--skill-citations",
        ],
        cwd=ROOT,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr.decode(errors="replace")


@pytest.mark.parametrize(
    "kind", ["observations-a", "archive-a"], ids=["live", "archive"]
)
@pytest.mark.parametrize(
    "source", ["post_tool_hook", "session_close"], ids=["post-tool", "session-close"]
)
def test_216b_b09_telemetry_is_not_a_receipt(
    source: str, kind: str, entorno: dict[str, Path]
) -> None:
    """b-09: telemetry content does not suppress an absent receipt.

    Before: portable observation destinations receive telemetry-shaped content.
    During: only the receipt file is considered by the implementation.
    After: no receipt warns and a matching receipt silences the same route.
    """
    ruta = destino(kind, entorno)
    content = json.dumps({"source": source}) + "\n"
    data = sobre(
        "Write", str(ruta), tool_input={"file_path": str(ruta), "content": content}
    )
    assert MODULE.notice_for_payload(payload_bytes(data), entorno["repo"]) is not None
    emite_recibo(entorno["repo"], data, cwd=ROOT, force_root=True)
    assert MODULE.notice_for_payload(payload_bytes(data), entorno["repo"]) is None


@pytest.mark.parametrize(
    "shape",
    ["link", "cwd", "path", "edits", "private-new"],
    ids=["link", "cwd", "path", "edits", "private-new"],
)
def test_216b_b10_forms_warn_direct_and_process(
    shape: str,
    tmp_path: Path,
    entorno: dict[str, Path],
    enlaza: Any,
) -> None:
    """b-10: every supported route spelling warns in direct and process calls.

    Before: one normalized route form is selected from the closed list.
    During: the real function and a separate hook process classify it.
    After: both paths return rc zero and the same informative notice.
    """
    target = entorno["a"] / ".agent" / "runtime" / "memory"
    target.mkdir(parents=True)
    if shape == "link":
        link = enlaza(tmp_path / "linked-memory", target)
        data = sobre("Write", str(link / "observations.jsonl"))
    elif shape == "cwd":
        data = sobre(
            "Write",
            ".agent/runtime/memory/observations.jsonl",
            cwd=str(entorno["a"]),
        )
    elif shape == "path":
        data = sobre(
            "Write", None, tool_input={"path": str(target / "observations.jsonl")}
        )
    elif shape == "edits":
        data = sobre(
            "MultiEdit",
            None,
            tool_input={
                "edits": [
                    {"file_path": str(target / "new.md")},
                    {"file_path": str(target / "observations.jsonl")},
                ]
            },
        )
    else:
        data = sobre(
            "Write",
            str(entorno["config"] / "projects" / "nuevo" / "memory" / "sub" / "x.md"),
        )
    assert (
        MODULE.notice_for_payload(payload_bytes(data), entorno["repo"]) == MODULE.NOTICE
    )
    result = ejecuta(
        payload_bytes(data),
        entorno["neutral"],
        {"CLAUDE_CONFIG_DIR": str(entorno["config"])},
    )
    assert result.returncode == 0 and result.stderr == b""
    assert (
        json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
        == MODULE.NOTICE
    )


def test_216b_b10_relative_without_cwd_is_silent_but_with_cwd_warns(
    entorno: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """b-10: relative routes need the envelope cwd, never process cwd.

    Before: the same relative observations route is sent with and without cwd.
    During: direct and process calls use isolated current directories.
    After: absent cwd is silent, while explicit cwd warns in both paths.
    """
    target = entorno["a"] / ".agent" / "runtime" / "memory"
    target.mkdir(parents=True)
    relative_route = ".agent/runtime/memory/observations.jsonl"
    without = sobre("Write", relative_route, con_cwd=False)
    with_cwd = sobre("Write", relative_route, cwd=str(entorno["a"]))
    assert "cwd" not in without
    monkeypatch.chdir(entorno["a"])
    assert MODULE.notice_for_payload(payload_bytes(without), entorno["repo"]) is None
    assert (
        MODULE.notice_for_payload(payload_bytes(with_cwd), entorno["repo"])
        == MODULE.NOTICE
    )
    silent = ejecuta(
        payload_bytes(without),
        entorno["a"],
        {"CLAUDE_CONFIG_DIR": str(entorno["config"])},
    )
    loud = ejecuta(
        payload_bytes(with_cwd),
        entorno["neutral"],
        {"CLAUDE_CONFIG_DIR": str(entorno["config"])},
    )
    assert silent.returncode == 0 and silent.stdout == b"" and silent.stderr == b""
    assert loud.returncode == 0 and loud.stderr == b""
    assert (
        json.loads(loud.stdout)["hookSpecificOutput"]["additionalContext"]
        == MODULE.NOTICE
    )
    no_route = sobre("Write", None, tool_input={"content": "x"})
    assert MODULE.notice_for_payload(payload_bytes(no_route), entorno["repo"]) is None
    no_route_result = ejecuta(
        payload_bytes(no_route),
        entorno["neutral"],
        {"CLAUDE_CONFIG_DIR": str(entorno["config"])},
    )
    assert no_route_result.returncode == 0
    assert no_route_result.stdout == b""
    assert no_route_result.stderr == b""


@pytest.mark.parametrize(
    "project", ["proy-a", "otro"], ids=["transcript-project", "other-project"]
)
def test_216b_b11_private_memory_any_project(
    project: str, entorno: dict[str, Path]
) -> None:
    """b-11: every project below the active configuration can warn.

    Before: one private-memory route is selected under a configured project.
    During: transcript identity is intentionally irrelevant to route matching.
    After: the active configuration path emits a notice.
    """
    ruta = entorno["config"] / "projects" / project / "memory" / "x.md"
    assert (
        MODULE.notice_for_payload(
            payload_bytes(sobre("Write", str(ruta))), entorno["repo"]
        )
        is not None
    )


def test_216b_b11_projects_link_is_resolved(
    entorno: dict[str, Path], enlaza: Any
) -> None:
    """b-11: resolved projects links identify private memory.

    Before: projects is represented once by a link and once by its real path.
    During: both route forms are resolved and then checked by components.
    After: both route forms warn under the active configuration.
    """
    real = entorno["casa"] / "real-projects"
    real.mkdir()
    linked = enlaza(entorno["config"] / "projects", real)
    for route in (linked / "p" / "memory" / "x.md", real / "p" / "memory" / "y.md"):
        assert (
            MODULE.notice_for_payload(
                payload_bytes(sobre("Write", str(route))), entorno["repo"]
            )
            is not None
        )


@pytest.mark.parametrize("empty_value", [False, True], ids=["absent", "empty"])
def test_216b_b11_home_fallback_without_config(
    empty_value: bool, entorno: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """b-11: absent or empty config uses the isolated home fallback.

    Before: CLAUDE_CONFIG_DIR is absent or empty and no projects link exists.
    During: the private-memory classifier selects casa/.claude.
    After: the fallback project memory route warns.
    """
    if empty_value:
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", "")
    else:
        monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    home_route = entorno["casa"] / ".claude" / "projects" / "p" / "memory" / "z.md"
    assert (
        MODULE.notice_for_payload(
            payload_bytes(sobre("Write", str(home_route))), entorno["repo"]
        )
        == MODULE.NOTICE
    )


@pytest.mark.parametrize(
    "ruta",
    [
        "outside/memory/x.md",
        "projects/p/otra/memory/x.md",
        "projects/p/memory",
        "projects/memory/x.md",
    ],
    ids=[
        "outside",
        "nested-memory",
        "memory-only",
        "missing-project",
    ],
)
def test_216b_b11_private_controls_and_neighbor(
    ruta: str, entorno: dict[str, Path]
) -> None:
    """b-11: private-memory lookalikes outside the declared layout stay silent.

    Before: a route resembles private memory but violates one layout component.
    During: the real classifier checks the configured projects root.
    After: the lookalike is silent while a neighboring valid route warns.
    """
    candidate = (
        entorno["casa"] / "fuera" / "memory" / "x.md"
        if ruta == "outside/memory/x.md"
        else entorno["config"] / ruta
    )
    assert (
        MODULE.notice_for_payload(
            payload_bytes(sobre("Write", str(candidate))), entorno["repo"]
        )
        is None
    )
    valid = entorno["config"] / "projects" / "p" / "memory" / "neighbor.md"
    assert (
        MODULE.notice_for_payload(
            payload_bytes(sobre("Write", str(valid))), entorno["repo"]
        )
        is not None
    )


def test_216b_b11_private_memory_nested_file_warns(
    entorno: dict[str, Path],
) -> None:
    """b-11: a file below a project memory directory emits a notice.

    Before: a nested file is placed under a valid private-memory directory.
    During: the private-memory classifier checks the complete relative layout.
    After: the nested file emits the informational notice.
    """
    ruta = entorno["config"] / "projects" / "p" / "memory" / "sub" / "x.md"
    assert (
        MODULE.notice_for_payload(
            payload_bytes(sobre("Write", str(ruta))), entorno["repo"]
        )
        is not None
    )


def test_216b_b11_second_configuration_is_not_active(entorno: dict[str, Path]) -> None:
    """b-11: a second unconfigured Claude directory is not covered.

    Before: one route is under a separate configuration tree.
    During: only CLAUDE_CONFIG_DIR is used for private-memory discovery.
    After: the separate route is silent and the active neighbor warns.
    """
    other = entorno["casa"] / ".claude-otra" / "projects" / "p" / "memory" / "x.md"
    assert (
        MODULE.notice_for_payload(
            payload_bytes(sobre("Write", str(other))), entorno["repo"]
        )
        is None
    )
    valid = entorno["config"] / "projects" / "p" / "memory" / "neighbor.md"
    assert (
        MODULE.notice_for_payload(
            payload_bytes(sobre("Write", str(valid))), entorno["repo"]
        )
        is not None
    )


@pytest.mark.parametrize(
    "case", ["file_path", "manual", "consumed", "content", "renamed"]
)
def test_216c_c11_recibo_invalido_avisa(case: str, entorno: dict[str, Path]) -> None:
    """Before: a covered route has a receipt; During: invalidate it; After: notice returns."""
    ruta = destino("observations-a", entorno)
    payload = sobre(
        "Write",
        str(ruta),
        tool_input={"file_path": str(ruta), "content": "alpha"},
    )
    if case == "file_path":
        pon_recibo(entorno["repo"], ruta)
        assert (
            MODULE.notice_for_payload(payload_bytes(payload), entorno["repo"])
            == MODULE.NOTICE
        )
        return
    receipt = emite_recibo(entorno["repo"], payload, cwd=ROOT, force_root=True)
    assert MODULE.notice_for_payload(payload_bytes(payload), entorno["repo"]) is None
    if case == "manual":
        receipt.with_name("emisiones.jsonl").unlink()
    elif case == "consumed":
        ruta.parent.mkdir(parents=True, exist_ok=True)
        ruta.write_text("changed", encoding="utf-8")
    elif case == "content":
        payload = sobre(
            "Write",
            str(ruta),
            tool_input={"file_path": str(ruta), "content": "beta"},
        )
    else:
        receipt.rename(receipt.with_name("renombrado.json"))
    assert (
        MODULE.notice_for_payload(payload_bytes(payload), entorno["repo"])
        == MODULE.NOTICE
    )


@pytest.mark.parametrize("case", ["private", "portable", "repo_root"])
def test_216c_c14_misma_raiz(case: str, entorno: dict[str, Path]) -> None:
    """Before: motor and destino are linked; During: emit and run the real guard; After: stdout is empty."""
    motor = entorno["repo"].parent / "motor-c14"
    destino_root = entorno["repo"].parent / "destino-c14"
    neutral = entorno["neutral"]
    motor.mkdir(parents=True, exist_ok=True)
    destino_root.mkdir(parents=True, exist_ok=True)
    (motor / ".claude").mkdir()
    (motor / ".agent" / "hooks").mkdir(parents=True)
    (motor / ".agent" / "hooks" / "guard_paths.py").write_text(
        "raise SystemExit(0)\n", encoding="utf-8"
    )
    (destino_root / ".claude").mkdir()
    link = destino_root / ".agent" / "config" / "motor_destination_link.json"
    link.parent.mkdir(parents=True)
    link.write_text(json.dumps({"motor_root": str(motor)}), encoding="utf-8")
    private = entorno["config"] / "projects" / "p" / "memory" / "x.md"
    portable = destino_root / ".agent" / "runtime" / "memory" / "observations.jsonl"
    if case == "private":
        payload = sobre("Write", str(private), cwd=str(motor))
        receipt = emite_recibo(motor, payload, cwd=motor, force_root=False)
        expected_root = motor
        other_root = destino_root
    elif case == "portable":
        payload = sobre("Write", str(portable), cwd=str(motor))
        receipt = emite_recibo(motor, payload, cwd=motor, force_root=False)
        expected_root = destino_root
        other_root = motor
    else:
        payload = sobre("Write", str(private), cwd=str(neutral))
        receipt = emite_recibo(motor, payload, cwd=neutral, force_root=True)
        expected_root = motor
        other_root = neutral
    assert (
        receipt.parent == expected_root / ".agent" / "runtime" / "memory" / "receipts"
    ), "Aviso: el recibo no quedo en la raiz esperada"
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            str(ROOT / ".agent" / "hooks" / "claude_guard_entry.py"),
        ],
        input=payload_bytes(payload),
        cwd=motor,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0
    assert result.stdout == b""
    other_receipts = other_root / ".agent" / "runtime" / "memory" / "receipts"
    other_receipts.mkdir(parents=True, exist_ok=True)
    receipt.rename(other_receipts / receipt.name)
    ledger = receipt.parent / "emisiones.jsonl"
    ledger.rename(other_receipts / "emisiones.jsonl")
    moved = subprocess.run(
        [
            sys.executable,
            "-B",
            str(ROOT / ".agent" / "hooks" / "claude_guard_entry.py"),
        ],
        input=payload_bytes(payload),
        cwd=motor,
        capture_output=True,
        check=False,
    )
    assert moved.returncode == 0
    notice = json.loads(moved.stdout)["hookSpecificOutput"]["additionalContext"]
    assert notice == MODULE.NOTICE


@pytest.mark.parametrize("case", ["missing", "raises", "timeout", "healthy"])
def test_216c_c15_comprobador_que_falla(case: str, entorno: dict[str, Path]) -> None:
    """Before: a copied hook has a receipt; During: vary its checker; After: only a healthy checker stays silent."""
    root = entorno["repo"].parent / "checker-c15"
    hook_path = root / ".agent" / "hooks" / "pretooluse_memory_admit_notice.py"
    hook_path.parent.mkdir(parents=True)
    (root / ".claude").mkdir()
    shutil.copy2(MODULE_PATH, hook_path)
    checker = root / "scripts" / "check_memory_admission.py"
    if case == "raises":
        checker.parent.mkdir(parents=True)
        checker.write_text("raise SystemExit(3)\n", encoding="utf-8")
    elif case == "timeout":
        checker.parent.mkdir(parents=True)
        checker.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
    elif case == "healthy":
        checker.parent.mkdir(parents=True)
        checker.write_text("pass\n", encoding="utf-8")
    ruta = root / ".agent" / "runtime" / "memory" / "observations.jsonl"
    pon_recibo(root, ruta)
    spec = importlib.util.spec_from_file_location(f"c15_{case}", hook_path)
    assert spec is not None and spec.loader is not None
    copied = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(copied)
    if case == "timeout":
        copied.CHECK_TIMEOUT_S = 1
    notice = copied.notice_for_payload(payload_bytes(sobre("Write", str(ruta))), root)
    assert notice == (None if case == "healthy" else copied.NOTICE)
