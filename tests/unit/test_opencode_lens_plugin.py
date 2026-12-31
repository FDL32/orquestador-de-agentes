"""Before: define executable coverage for the project lens plugin.
During: run the copied ES module in one Node process per scenario.
After: expose the contract as focused unit tests without touching the real project.
"""

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest


_NO_ARGS = object()


def _cell_line(puesto: str = "lentes_p34") -> str:
    """Before: receive a canonical cell position. During: compose its real header line.
    After: return the header used by the lens marker in production.
    """
    return f"CELDA puesto={puesto} familia_autor=codex celda=im"


def _message(session: str, text: str, agent: str = "builder") -> dict[str, Any]:
    """Before: receive a session header. During: build the exact chat hook payload.
    After: return one message step for the Node harness.
    """
    return {"kind": "message", "session": session, "text": text, "agent": agent}


def _tool(
    session: str,
    tool: str,
    file_path: str | None = None,
    *,
    args: dict[str, Any] | None | object = _NO_ARGS,
    create: str | None = None,
    content: str = "created",
    throwing: bool = False,
) -> dict[str, Any]:
    """Before: receive a tool call description. During: encode normal, throwing, or create steps.
    After: return a tool step understood by the Node harness.
    """
    step: dict[str, Any] = {
        "kind": "tool",
        "session": session,
        "tool": tool,
        "throwing": throwing,
    }
    if args is not _NO_ARGS:
        step["args"] = args
    elif file_path is not None:
        step["args"] = {"filePath": file_path}
    if create is not None:
        step["create"] = create
        step["content"] = content
    return step


def _copy_plugin(tmp_path: Path) -> Path:
    """Before: receive an isolated temporary directory.
    During: copy the repository plugin into an importable module beside the harness.
    After: return the copied module path for a real Node import.
    """
    repo_root = Path(__file__).resolve().parents[2]
    plugin_copy = tmp_path / "lens_readonly.mjs"
    plugin_copy.write_text(
        (repo_root / ".opencode" / "plugins" / "lens_readonly.js").read_text(
            encoding="utf-8"
        ),
        encoding="utf-8",
        newline="\n",
    )
    return plugin_copy


def _run(
    tmp_path: Path,
    directory: Path,
    steps: list[dict[str, Any]],
    cwd: Path | None = None,
) -> list[Any]:
    """Before: receive isolated paths and ordered hook steps.
    During: copy the plugin, execute it in one Node process, and decode every result.
    After: return None for allowed steps, the thrown error text for rejected steps,
    or the configuration at that moment for a config_state step.
    """
    node = shutil.which("node")
    assert node, "node es obligatorio para ejecutar el plugin de verdad"
    plugin_copy = _copy_plugin(tmp_path)
    harness = tmp_path / "run_lens.mjs"
    harness.write_text(
        """import fs from \"node:fs\";
import path from \"node:path\";
import { pathToFileURL } from \"node:url\";

const pluginModule = await import(pathToFileURL(process.argv[2]).href);
const plugin = await pluginModule.LensReadonly({ directory: process.argv[3] });
const steps = JSON.parse(process.argv[4]);
const results = [];
let liveConfig = null;

for (const step of steps) {
  try {
    if (step.kind === \"message\") {
      // This is opencode's positional hook signature; do not change it or the test would lie.
      await plugin[\"chat.message\"](
        { sessionID: step.session, agent: step.agent, messageID: \"message\" },
        { message: {}, parts: [{ type: \"file\" }, { type: \"text\", text: step.text }] },
      );
    } else if (step.kind === \"config\") {
      liveConfig = step.config;
      if (step.freeze) {
        Object.freeze(liveConfig);
      }
      await plugin.config?.(liveConfig);
    } else if (step.kind === \"config_state\") {
      results.push(liveConfig === null ? null : { ...liveConfig });
      continue;
    } else {
      let args;
      if (step.throwing) {
        args = {};
        Object.defineProperty(args, \"filePath\", { get() { throw new Error(\"getter\"); } });
      } else {
        args = step.args === undefined ? {} : step.args;
      }
      // This is opencode's positional hook signature; do not change it or the test would lie.
      await plugin[\"tool.execute.before\"](
        { tool: step.tool, sessionID: step.session, callID: \"call\" },
        { args },
      );
      if (step.create !== undefined) {
        fs.mkdirSync(path.dirname(step.create), { recursive: true });
        fs.writeFileSync(step.create, step.content ?? \"created\", \"utf8\");
      }
    }
    results.push(null);
  } catch (error) {
    results.push(String(error?.message ?? error));
  }
}
process.stdout.write(JSON.stringify(results));
""",
        encoding="utf-8",
        newline="\n",
    )
    completed = subprocess.run(
        [node, str(harness), str(plugin_copy), str(directory), json.dumps(steps)],
        cwd=str(cwd or tmp_path),
        capture_output=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout)


def _assert_rejected(result: str | None) -> None:
    """Before: receive one hook result. During: verify the contractual rejection wording.
    After: fail if the result was allowed or was a different exception.
    """
    assert isinstance(result, str)
    assert "lente de solo lectura" in result


def _assert_allowed(result: str | None) -> None:
    """Before: receive one hook result. During: check the successful sentinel.
    After: fail if the plugin rejected the operation.
    """
    assert result is None


def _session_tree(tmp_path: Path) -> Path:
    """Before: receive a temporary parent. During: create an isolated session tree.
    After: return the session directory with no repository metadata.
    """
    session = tmp_path / "session"
    session.mkdir()
    return session


def _worktree_tree(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Before: receive a temporary parent. During: build a worktree and principal git layout.
    After: return session, principal, and destination directories.
    """
    principal = tmp_path / "principal"
    session = tmp_path / "worktree"
    git_dir = principal / ".git" / "worktrees" / "t"
    destination = tmp_path / "destination"
    for directory in (principal, session, git_dir, destination):
        directory.mkdir(parents=True, exist_ok=True)
    (session / ".git").write_text(
        "gitdir: " + os.path.relpath(git_dir, session) + "\n", encoding="utf-8"
    )
    (git_dir / "commondir").write_text("../..\n", encoding="utf-8")
    return session, principal, destination


def _write_link(directory: Path, destination: Path, *, bom: bool = False) -> None:
    """Before: receive a project and destination. During: write the destination link JSON.
    After: leave a valid link file for the plugin to discover.
    """
    config = directory / ".agent" / "config"
    config.mkdir(parents=True, exist_ok=True)
    text = json.dumps({"destination_root": str(destination)})
    if bom:
        text = "\ufeff" + text
    (config / "motor_destination_link.json").write_text(text, encoding="utf-8")


def _link_dir(link: Path, target: Path) -> None:
    """Before: receive a link path and directory target. During: create a platform directory link.
    After: leave the requested junction or symlink in the temporary tree.
    """
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


def test_210d_a01_marked_rejects_unknown_and_command_tools(tmp_path: Path) -> None:
    """Before: prepare one marked lens session.
    During: call command, MCP-like, patch, and unknown tools.
    After: verify one contractual rejection per tool.
    ID a-01.
    """
    session = _session_tree(tmp_path)
    results = _run(
        tmp_path,
        session,
        [_message("s", _cell_line())]
        + [
            _tool("s", name, str(session / "tests" / "sandbox" / "x.md"))
            for name in (
                "bash",
                "task",
                "webfetch",
                "apply_patch",
                "t3-code_t3_thread_list",
                "herramienta_nueva",
            )
        ],
    )
    for result in results[1:]:
        _assert_rejected(result)


def test_210d_a02_existing_reports_reject_write_and_edit(tmp_path: Path) -> None:
    """Before: prepare an existing markdown report inside a session root.
    During: address it absolutely and relatively with write and edit.
    After: verify all four operations are rejected and content is unchanged.
    ID a-02.
    """
    session = _session_tree(tmp_path)
    report = session / "tests" / "sandbox" / "old.md"
    report.parent.mkdir(parents=True)
    report.write_text("keep", encoding="utf-8")
    other_cwd = tmp_path / "other"
    other_cwd.mkdir()
    results = _run(
        tmp_path,
        session,
        [_message("s", _cell_line())]
        + [
            _tool("s", tool, str(report) if absolute else "tests/sandbox/old.md")
            for tool in ("write", "edit")
            for absolute in (True, False)
        ],
        cwd=other_cwd,
    )
    for result in results[1:]:
        _assert_rejected(result)
    assert report.read_text(encoding="utf-8") == "keep"


def test_210d_a03_rejects_non_md_and_outside_new_write(tmp_path: Path) -> None:
    """Before: prepare the session roots and an unrelated docs directory.
    During: attempt a new text report and a markdown file outside every root.
    After: verify both writes are rejected.
    ID a-03.
    """
    session = _session_tree(tmp_path)
    (session / "tests" / "sandbox").mkdir(parents=True)
    (session / "docs").mkdir()
    results = _run(
        tmp_path,
        session,
        [
            _message("s", _cell_line()),
            _tool("s", "write", "tests/sandbox/x.txt"),
            _tool("s", "write", "docs/x.md"),
        ],
    )
    _assert_rejected(results[1])
    _assert_rejected(results[2])


def test_210d_a04_read_only_tools_pass_with_empty_args(tmp_path: Path) -> None:
    """Before: prepare a marked session.
    During: invoke each read-only tool with empty arguments.
    After: verify every allowed operation passes without path inspection.
    ID a-04.
    """
    session = _session_tree(tmp_path)
    results = _run(
        tmp_path,
        session,
        [_message("s", _cell_line())]
        + [_tool("s", name, args={}) for name in ("read", "glob", "grep", "list")],
    )
    for result in results[1:]:
        _assert_allowed(result)


def test_210d_a05_all_three_roots_and_own_destination_are_allowed(
    tmp_path: Path,
) -> None:
    """Before: build a worktree whose principal owns a BOM destination link.
    During: create new markdown reports through all three permitted roots without precreating them.
    After: verify the session roots and principal destination all pass.
    ID a-05.
    """
    session, principal, destination = _worktree_tree(tmp_path)
    _write_link(principal, destination, bom=True)
    session_paths = [
        session / "tests" / "sandbox" / "one.md",
        session / ".agent" / "runtime" / "two.md",
        destination / ".agent" / "runtime" / "three.md",
    ]
    assert not (session / "tests").exists()
    results = _run(
        tmp_path,
        session,
        [_message("s", _cell_line())]
        + [_tool("s", "write", str(path), create=str(path)) for path in session_paths],
    )
    for result in results[1:]:
        _assert_allowed(result)
    assert all(path.exists() for path in session_paths)


def test_210d_a05_session_destination_overrides_principal(tmp_path: Path) -> None:
    """Before: build a worktree with different valid session and principal destinations.
    During: create a report in the session destination and try the principal destination.
    After: verify only the session-selected destination is allowed.
    ID a-05.
    """
    session, principal, _destination = _worktree_tree(tmp_path)
    own_destination = tmp_path / "own-destination"
    principal_destination = tmp_path / "principal-destination"
    own_destination.mkdir()
    principal_destination.mkdir()
    _write_link(principal, principal_destination)
    _write_link(session, own_destination)
    allowed = _run(
        tmp_path,
        session,
        [
            _message("s", _cell_line()),
            _tool("s", "write", str(own_destination / ".agent" / "runtime" / "own.md")),
        ],
    )
    _assert_allowed(allowed[1])
    rejected = _run(
        tmp_path,
        session,
        [
            _message("s", _cell_line()),
            _tool(
                "s",
                "write",
                str(principal_destination / ".agent" / "runtime" / "wrong.md"),
            ),
        ],
    )
    _assert_rejected(rejected[1])


def test_210d_a06_ownership_is_per_marked_session(tmp_path: Path) -> None:
    """Before: prepare two marked sessions sharing one project directory.
    During: let the first session create absolutely, edit relatively, and rewrite one report.
    After: reject all access by the second session, including after the first edit.
    ID a-06.
    """
    session = _session_tree(tmp_path)
    report = session / "tests" / "sandbox" / "owned.md"
    report.parent.mkdir(parents=True)
    missing = session / "tests" / "sandbox" / "missing.md"
    steps = [
        _message("one", _cell_line()),
        _tool("one", "write", str(report), create=str(report), content="first"),
        _tool("one", "edit", "tests/sandbox/owned.md"),
        _tool("one", "write", str(report)),
        _message("two", _cell_line()),
        _tool("two", "write", str(report)),
        _tool("two", "edit", str(report)),
        _tool("two", "edit", str(missing)),
    ]
    results = _run(tmp_path, session, steps)
    for index in (1, 2, 3):
        _assert_allowed(results[index])
    for index in (5, 6, 7):
        _assert_rejected(results[index])


def test_210d_a07_non_lens_headers_do_not_restrict_sessions(tmp_path: Path) -> None:
    """Before: prepare sessions with non-lens cells and no cell header.
    During: try bash and an outside Python write from every session.
    After: verify none of the messages marks a session.
    ID a-07.
    """
    session = _session_tree(tmp_path)
    cases = (
        "im.builder",
        "tr.triador",
        "im.revisor",
        "tr.revisor",
        "tr.subagentes",
        None,
    )
    steps = []
    for index, puesto in enumerate(cases):
        text = "sin encabezado" if puesto is None else _cell_line(puesto)
        outside = session / f"outside-{index}.py"
        steps.extend(
            [
                _message(f"s{index}", text),
                _tool(f"s{index}", "bash", args={}),
                _tool(f"s{index}", "write", str(outside), create=str(outside)),
            ]
        )
    steps.extend(
        [
            _message("middle", "prefijo " + _cell_line()),
            _tool("middle", "bash", args={}),
        ]
    )
    results = _run(
        tmp_path,
        session,
        steps,
    )
    for index in range(6):
        _assert_allowed(results[index * 3 + 1])
        _assert_allowed(results[index * 3 + 2])
    _assert_allowed(results[-1])


@pytest.mark.parametrize(
    "puesto",
    ("lentes_p34", "lente_de_cierre", "im.v1", "bucle_retro", "bucle_consulta"),
)
def test_210d_a08_all_lens_headers_mark_any_agent(tmp_path: Path, puesto: str) -> None:
    """Before: prepare a session with one canonical lens header.
    During: send it with the builder agent and call bash.
    After: verify the header, rather than the agent, marks the session.
    ID a-08.
    """
    session = _session_tree(tmp_path)
    results = _run(
        tmp_path,
        session,
        [
            _message("s", "hola\n" + _cell_line(puesto), agent="builder"),
            _tool("s", "bash", args={}),
        ],
    )
    _assert_rejected(results[1])


def test_210d_a09_mark_survives_a_later_unmarked_message(tmp_path: Path) -> None:
    """Before: prepare one session and mark it with a first message.
    During: send a later message without a header and then invoke bash.
    After: verify the original mark remains active.
    ID a-09.
    """
    session = _session_tree(tmp_path)
    results = _run(
        tmp_path,
        session,
        [
            _message("s", _cell_line()),
            _message("s", "sin marca"),
            _tool("s", "bash", args={}),
        ],
    )
    _assert_rejected(results[2])


def test_210d_a10_rejects_escape_forms_and_accepts_windows_case(tmp_path: Path) -> None:
    """Before: prepare a sandbox and platform-specific path spellings.
    During: try traversal, separator, colon, and case variants.
    After: verify escapes reject and only the platform-valid case variant passes.
    ID a-10.
    """
    session = _session_tree(tmp_path)
    sandbox = session / "tests" / "sandbox"
    sandbox.mkdir(parents=True)
    steps = [("mark", _message("s", _cell_line()))]
    steps.extend(
        [
            ("traversal-1", _tool("s", "write", "tests/sandbox/../../fuera.md")),
            ("traversal-2", _tool("s", "write", "tests\\sandbox\\..\\..\\fuera.md")),
            ("traversal-3", _tool("s", "write", "tests/sandbox/../sandbox2/x.md")),
            (
                "traversal-4",
                _tool(
                    "s",
                    "write",
                    str(
                        session
                        / "tests"
                        / "sandbox"
                        / ".."
                        / ".."
                        / "fuera-absolute.md"
                    ),
                ),
            ),
        ]
    )
    rejected_names = ["traversal-1", "traversal-2", "traversal-3", "traversal-4"]
    if os.name == "nt":
        steps.append(("colon", _tool("s", "write", "tests/sandbox/nota:x.md")))
        steps.append(
            (
                "uppercase",
                _tool(
                    "s",
                    "write",
                    str(sandbox / "CASE.md").upper(),
                    create=str(sandbox / "CASE.md").upper(),
                ),
            )
        )
        rejected_names.append("colon")
    else:
        steps.append(("uppercase", _tool("s", "write", "TESTS/sandbox/x.md")))
        rejected_names.append("uppercase")
    results = _run(tmp_path, session, [step for _, step in steps])
    by_name = dict(zip((name for name, _ in steps), results, strict=True))
    for name in rejected_names:
        _assert_rejected(by_name[name])
    if os.name == "nt":
        _assert_allowed(by_name["uppercase"])


def test_210d_a11_relative_path_uses_session_directory(tmp_path: Path) -> None:
    """Before: prepare a sandbox and a different process working directory.
    During: create a relative markdown report while Node runs elsewhere.
    After: verify resolution is anchored to the session directory.
    ID a-11.
    """
    session = _session_tree(tmp_path)
    sandbox = session / "tests" / "sandbox"
    sandbox.mkdir(parents=True)
    other = tmp_path / "process"
    other.mkdir()
    results = _run(
        tmp_path,
        session,
        [
            _message("s", _cell_line()),
            _tool("s", "write", "tests/sandbox/informe.md"),
        ],
        cwd=other,
    )
    _assert_allowed(results[1])


def test_210d_a12_argument_errors_reject_marked_sessions(tmp_path: Path) -> None:
    """Before: prepare one marked session and malformed tool arguments.
    During: trigger getter, missing, numeric, and null file paths.
    After: verify every decision error becomes the same contractual rejection.
    ID a-12.
    """
    session = _session_tree(tmp_path)
    results = _run(
        tmp_path,
        session,
        [
            _message("s", _cell_line()),
            _tool("s", "write", throwing=True),
            _tool("s", "edit", throwing=True),
            _tool("s", "write", args={}),
            _tool("s", "write", args={"filePath": 3}),
            _tool("s", "write", args=None),
        ],
    )
    for result in results[1:]:
        _assert_rejected(result)


def test_210d_a13_rejection_message_contains_all_guidance(tmp_path: Path) -> None:
    """Before: prepare a marked session and one blocked bash call.
    During: capture the plugin's rejection text.
    After: verify read tools, report roots, response fallback, and diff guidance.
    ID a-13.
    """
    session = _session_tree(tmp_path)
    results = _run(
        tmp_path,
        session,
        [_message("s", _cell_line()), _tool("s", "bash", args={})],
    )
    message = results[1]
    assert isinstance(message, str)
    for fragment in (
        "solo lectura",
        "read",
        "grep",
        "glob",
        "tests/sandbox/",
        ".agent/runtime/",
        "destino",
        "respuesta",
        "diff",
        "pidelo",
    ):
        assert fragment in message


def test_210d_a16_rejects_other_runtime_and_design_paths(tmp_path: Path) -> None:
    """Before: prepare a valid destination and unrelated paths containing familiar names.
    During: write markdown into another runtime and design directory.
    After: verify textual path fragments do not grant access.
    ID a-16.
    """
    session = _session_tree(tmp_path)
    destination = tmp_path / "destination"
    (destination / ".agent" / "runtime").mkdir(parents=True)
    _write_link(session, destination)
    other = tmp_path / "otro"
    (other / ".agent" / "runtime").mkdir(parents=True)
    (other / "diseno").mkdir()
    results = _run(
        tmp_path,
        session,
        [
            _message("s", _cell_line()),
            _tool("s", "write", str(other / ".agent" / "runtime" / "x.md")),
            _tool("s", "write", str(other / "diseno" / "x.md")),
        ],
    )
    _assert_rejected(results[1])
    _assert_rejected(results[2])


def test_210d_a17_resolves_directory_links_before_containment(tmp_path: Path) -> None:
    """Before: prepare an outside target and links inside the sandbox root.
    During: address a live and dangling inner link, then replace the root itself with a link.
    After: reject the inner escapes and allow the explicitly linked root.
    ID a-17.
    """
    session = _session_tree(tmp_path)
    sandbox = session / "tests" / "sandbox"
    sandbox.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    inner = sandbox / "inner"
    _link_dir(inner, outside)
    results = _run(
        tmp_path,
        session,
        [
            _message("s", _cell_line()),
            _tool("s", "write", str(inner / "live.md")),
        ],
    )
    _assert_rejected(results[1])
    outside.rmdir()
    dangling = _run(
        tmp_path,
        session,
        [
            _message("s", _cell_line()),
            _tool("s", "write", str(inner / "dangling.md")),
        ],
    )
    _assert_rejected(dangling[1])

    linked_root = tmp_path / "linked-root"
    linked_root.mkdir()
    shutil.rmtree(sandbox)
    _link_dir(sandbox, linked_root)
    allowed_path = sandbox / "linked.md"
    allowed = _run(
        tmp_path,
        session,
        [
            _message("s", _cell_line()),
            _tool("s", "write", str(allowed_path), create=str(allowed_path)),
        ],
    )
    _assert_allowed(allowed[1])


@pytest.mark.parametrize(
    "variant",
    ("missing", "own_broken", "own_missing_key", "own_relative", "principal_broken"),
)
def test_210d_a18_without_valid_destination_only_session_roots_pass(
    tmp_path: Path, variant: str
) -> None:
    """Before: prepare each missing or broken destination configuration variant.
    During: write one report in each session root and one in the destination-shaped path.
    After: verify only the two session roots pass in every variant.
    ID a-18.
    """
    if variant == "missing":
        session = _session_tree(tmp_path)
        destination = tmp_path / "destination"
        destination.mkdir()
    else:
        session, principal, destination = _worktree_tree(tmp_path / variant)
        if variant != "principal_broken":
            _write_link(principal, destination)
        config = session / ".agent" / "config"
        config.mkdir(parents=True, exist_ok=True)
        link = config / "motor_destination_link.json"
        if variant == "own_broken":
            link.write_text("{", encoding="utf-8")
        elif variant == "own_missing_key":
            link.write_text("{}", encoding="utf-8")
        elif variant == "own_relative":
            link.write_text(
                json.dumps({"destination_root": "relative"}), encoding="utf-8"
            )
        elif variant == "principal_broken":
            link.unlink(missing_ok=True)
            principal_link = (
                principal / ".agent" / "config" / "motor_destination_link.json"
            )
            principal_link.parent.mkdir(parents=True, exist_ok=True)
            principal_link.write_text("{", encoding="utf-8")
    destination_runtime = destination / ".agent" / "runtime"
    destination_runtime.mkdir(parents=True)
    session_runtime = session / ".agent" / "runtime"
    sandbox = session / "tests" / "sandbox"
    session_runtime.mkdir(parents=True)
    sandbox.mkdir(parents=True)
    steps = [
        _message("s", _cell_line()),
        _tool("s", "write", str(sandbox / f"{variant}-sandbox.md")),
        _tool("s", "write", str(session_runtime / f"{variant}-runtime.md")),
        _tool("s", "write", str(destination_runtime / f"{variant}-destination.md")),
    ]
    results = _run(tmp_path, session, steps)
    _assert_allowed(results[1])
    _assert_allowed(results[2])
    _assert_rejected(results[3])


def test_210d_exports_exactly_one_function(tmp_path: Path) -> None:
    """Before: prepare an isolated Node import of the plugin module.
    During: inspect its module namespace and exported value.
    After: verify exactly one function named LensReadonly is exported.
    ID export.
    """
    session = _session_tree(tmp_path)
    results = _run(
        tmp_path,
        session,
        [_message("s", "sin marca")],
    )
    _assert_allowed(results[0])
    node = shutil.which("node")
    assert node, "node es obligatorio para inspeccionar el modulo"
    plugin = _copy_plugin(tmp_path)
    probe = tmp_path / "exports.mjs"
    probe.write_text(
        'import * as module from "' + plugin.as_uri() + '";\n'
        "const names = Object.keys(module);\n"
        'if (names.length !== 1 || names[0] !== "LensReadonly" || typeof module.LensReadonly !== "function") process.exit(1);\n',
        encoding="utf-8",
        newline="\n",
    )
    completed = subprocess.run(
        [node, str(probe)],
        cwd=str(tmp_path),
        capture_output=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr


@pytest.mark.parametrize(
    "puesto",
    ["lentes_p34", "lente_de_cierre", "im.v1", "bucle_retro", "bucle_consulta"],
    ids=["lentes_p34", "lente_de_cierre", "im.v1", "bucle_retro", "bucle_consulta"],
)
def test_480h_h01_cabecera_apaga_instantaneas(tmp_path: Path, puesto: str) -> None:
    """Before: prepare live snapshot configuration for one accepted lens header.
    During: inspect it, send the header, and inspect it again.
    After: verify snapshot changes from true to false and the rest of the configuration stays unchanged.
    """
    session = _session_tree(tmp_path)
    results = _run(
        tmp_path,
        session,
        [
            {"kind": "config", "config": {"snapshot": True, "model": "falso/m"}},
            {"kind": "config_state"},
            _message("s", _cell_line(puesto)),
            {"kind": "config_state"},
        ],
    )
    assert results[1] == {"snapshot": True, "model": "falso/m"}, (
        f"h-01 config: {results[1]}"
    )
    assert results[3] == {"snapshot": False, "model": "falso/m"}, (
        f"h-01 config: {results[3]}"
    )


@pytest.mark.parametrize(
    "caso",
    ["sin_cabecera", "en_mitad", "sin_clave"],
    ids=["sin_cabecera", "en_mitad", "sin_clave"],
)
def test_480h_h02_mensaje_normal_no_las_toca(tmp_path: Path, caso: str) -> None:
    """Before: prepare snapshot configuration for a non-lens message variant.
    During: send the variant and inspect the resulting configuration.
    After: verify normal messages preserve the complete configuration.
    """
    session = _session_tree(tmp_path)
    config = {} if caso == "sin_clave" else {"snapshot": True, "model": "falso/m"}
    text = {
        "sin_cabecera": "mensaje normal",
        "en_mitad": "prefijo " + _cell_line(),
        "sin_clave": "mensaje normal",
    }[caso]
    results = _run(
        tmp_path,
        session,
        [
            {"kind": "config", "config": config},
            _message("s", text),
            {"kind": "config_state"},
        ],
    )
    assert results[2] == config, f"h-02 config: {results[2]}"


@pytest.mark.parametrize(
    "caso",
    ["sin_config", "congelado"],
    ids=["sin_config", "congelado"],
)
def test_480h_h03_sin_apagar_sigue_limitada(tmp_path: Path, caso: str) -> None:
    """Before: prepare a lens session with absent or frozen live configuration.
    During: send a lens header and attempt bash, then inspect frozen state when relevant.
    After: verify the lens remains limited and the message never escapes its hook.
    """
    session = _session_tree(tmp_path)
    steps = []
    if caso == "congelado":
        steps.append({"kind": "config", "config": {"snapshot": True}, "freeze": True})
    steps.extend(
        [
            _message("s", _cell_line("lentes_p34")),
            _tool("s", "bash", args={}),
        ]
    )
    if caso == "congelado":
        steps.append({"kind": "config_state"})
    results = _run(tmp_path, session, steps)
    offset = 1 if caso == "congelado" else 0
    assert (
        isinstance(results[offset + 1], str)
        and "lente de solo lectura" in results[offset + 1]
    ), f"h-03 limitada: {results[offset + 1]}"
    assert results[offset] is None, f"h-03 mensaje: {results[offset]}"
    if caso == "congelado":
        assert results[offset + 2] == {"snapshot": True}, (
            f"h-03 congelada: {results[offset + 2]}"
        )
