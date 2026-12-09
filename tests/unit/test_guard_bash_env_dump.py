"""Production-path tests for the Bash environment-dump guard."""

from __future__ import annotations

import builtins
import importlib.util
import io
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


_ROOT = Path(__file__).resolve().parents[2]
_HOOK = _ROOT / ".agent" / "hooks" / "guard_bash_env_dump.py"
_ENTRY = _ROOT / ".agent" / "hooks" / "claude_guard_entry.py"
_GUARD_PATTERNS = ("printenv", "set", "Get-ChildItem Env:", "env", "python os.environ")


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(command: str, hook: Path = _HOOK) -> subprocess.CompletedProcess[bytes]:
    payload = {"tool_name": "Bash", "tool_input": {"command": command}}
    return subprocess.run(
        [sys.executable, str(hook)],
        input=json.dumps(payload).encode(),
        capture_output=True,
        cwd=_ROOT,
    )


def _assert_no_leak(text: str) -> None:
    if "X=SECRET" in text or "SNTL_XYZ_9" in text:
        raise AssertionError("environment value leaked")


def test_c_01_blocked_dumps_and_positive_control():
    blocked = [
        "printenv",
        "printenv>f",
        "printenv>>f",
        "printenv> f",
        "declare -p>f",
        "export -p>f",
        "set",
        "Get-ChildItem Env:",
        "env",
        "env > f",
        "env >> f",
        "set > f",
        "Get-ChildItem Env: > f",
        "printenv > f",
        'python -c "import os; print(os.environ)"',
    ]
    for command in blocked:
        result = _run(command)
        assert result.returncode != 0
        assert result.stderr
        assert all(
            value.encode() not in result.stderr for value in ("X=SECRET", "PATH=SECRET")
        )
    assert _run("env | cut -d= -f1").returncode == 0
    assert _run("printenv | cut -d= -f1").returncode == 0
    assert _run("printenv FOO").returncode != 0


def test_c_02_name_only_filters_and_controls():
    allowed = [
        "env | cut -d= -f1",
        "env | cut -d'=' -f1",
        "env | cut -d '=' -f1",
        "env | awk -F= '{print $1}'",
        "env | sed 's/=.*//'",
        "env | grep -o '^[^=]*'",
        "env | cut -d= -f1 | sort",
        "Get-ChildItem Env: | Select-Object Name",
        'python -c "import os; print(list(os.environ))"',
    ]
    assert all(_run(command).returncode == 0 for command in allowed)
    assert _run("env | cut -d= -f1 && printenv").returncode != 0
    assert _run("env | cut -d'=' -f2").returncode != 0
    assert _run("env | awk -F= '{print $2}'").returncode != 0
    assert _run("env | tee f | cut -d= -f1").returncode != 0
    assert _run("Get-ChildItem Env: | Select-Object Name,Value").returncode != 0


def test_os_environ_directed_access_and_complete_materialization():
    assert _run("python -c \"import os; print(os.environ['PATH'])\"").returncode == 0
    assert (
        _run("python -c \"import os; print(os.environ.get('PATH'))\"").returncode == 0
    )
    assert _run('python -c "import os; print({**os.environ})"').returncode != 0
    assert _run('python -c "import os; print(str(os.environ))"').returncode != 0
    assert _run('python -c "import os; print(repr(os.environ))"').returncode != 0
    assert _run("env -0").returncode != 0
    assert _run("env --null").returncode != 0


def test_a5_01_python_aliases_and_formats():
    blocked = [
        'python -c "import os; e = os.environ; print(e)"',
        'python -c "import os; a = os.environ; b = os.environ; print(b)"',
        "python -c \"import os; print(f'{os.environ}')\"",
        "python -c \"import os; print('%s' % os.environ)\"",
        "python -c \"import os; print('{}'.format(os.environ))\"",
    ]
    assert all(_run(command).returncode == 2 for command in blocked)
    allowed = [
        "env | cut -d= -f1",
        "python -c \"import os; e = os.environ.get('HOME'); print(e)\"",
        "python -c \"import os; e = os.environ['HOME']; print(e)\"",
        "python -c \"import os; print('%s' % os.environ.get('HOME'))\"",
        "python -c \"import os; print('%s' % os.environ['HOME'])\"",
        "python -c \"import os; print(f'{os.environ['HOME']}')\"",
        "python -c \"import os; print(f'{os.environ.get('HOME')}')\"",
    ]
    assert all(_run(command).returncode == 0 for command in allowed)


def test_a5_02_interpreters_and_wrappers():
    blocked = [
        "perl -e 'print %ENV'",
        "perl -e 'use Data::Dumper; print Dumper(\\%ENV)'",
        "ruby -e 'puts ENV'",
        "ruby -e 'p ENV.to_h'",
        'node -e "console.log(process.env)"',
        'node -e "console.log(JSON.stringify(process.env))"',
        "sudo -u runner printenv",
        "xargs printenv",
        "/usr/bin/printenv",
        "/bin/printenv",
    ]
    assert all(_run(command).returncode == 2 for command in blocked)
    allowed = [
        "perl -e 'print keys %ENV'",
        "ruby -e 'puts ENV.keys'",
        "ruby -e \"puts ENV['HOME']\"",
        "ruby -e \"p ENV['HOME']\"",
        "ruby -e \"puts ENV.fetch('HOME')\"",
        'node -e "console.log(Object.keys(process.env))"',
        "sudo -u runner printenv | cut -d= -f1",
    ]
    assert all(_run(command).returncode == 0 for command in allowed)


def test_a5_06_perl_ruby_node_per_statement():
    blocked = [
        "ruby -e 'x=ENV.keys; puts ENV'",
        'node -e "x=Object.keys(process.env); console.log(process.env)"',
        "perl -e 'print keys %ENV; print %ENV'",
    ]
    assert all(_run(command).returncode == 2 for command in blocked)
    allowed = [
        "ruby -e 'puts ENV.keys'",
        'node -e "console.log(Object.keys(process.env))"',
        "perl -e 'print keys %ENV'",
    ]
    assert all(_run(command).returncode == 0 for command in allowed)


def test_a5_06b_newline_and_same_statement_adversarial():
    blocked = [
        "ruby -e 'x=ENV.keys\nputs ENV'",
        'node -e "x=Object.keys(process.env)\nconsole.log(process.env)"',
        "perl -e 'print keys %ENV\nprint %ENV'",
        "ruby -e 'puts ENV unless ENV.keys.empty?'",
        'node -e "x = Object.keys(process.env), console.log(process.env)"',
    ]
    assert all(_run(command).returncode == 2 for command in blocked)
    allowed = [
        "ruby -e 'puts ENV.keys'",
        'node -e "console.log(Object.keys(process.env))"',
        "perl -e 'print keys %ENV'",
    ]
    assert all(_run(command).returncode == 0 for command in allowed)


def test_a5_03_mutations_prove_each_new_mechanism_has_teeth(tmp_path):
    source = _HOOK.read_text(encoding="utf-8")
    cases = {
        "alias": 'python -c "import os; e = os.environ; print(e)"',
        "fstring": "python -c \"import os; print(f'{os.environ}')\"",
        "percent": "python -c \"import os; print('%s' % os.environ)\"",
        "format": "python -c \"import os; print('{}'.format(os.environ))\"",
        "perl": "perl -e 'print %ENV'",
        "ruby": "ruby -e 'puts ENV'",
        "node": 'node -e "console.log(process.env)"',
        "newline": "ruby -e 'x=ENV.keys\nputs ENV'",
        "same_statement": "ruby -e 'puts ENV unless ENV.keys.empty?'",
        "sudo": "sudo -u runner printenv",
        "xargs": "xargs printenv",
        "absolute": "/usr/bin/printenv",
    }
    mutations = {
        "alias": source.replace(
            "expanded = _expand_python_aliases(code)", "expanded = code"
        ),
        "fstring": source.replace('re.compile(r"\\{\\s*os\\.environ\\s*\\}"),', ""),
        "percent": source.replace(
            're.compile(r"%\\s*os\\.environ(?!\\s*[.\\[])\\b"),', ""
        ),
        "format": source.replace(
            're.compile(r"\\.format\\s*\\(\\s*os\\.environ\\s*\\)"),', ""
        ),
        "perl": source.replace("and _perl_dump(perl_code):", "and False:"),
        "ruby": source.replace("and _ruby_dump(ruby_code):", "and False:"),
        "node": source.replace("and _node_dump(node_code):", "and False:"),
        "newline": source.replace("re.IGNORECASE | re.DOTALL,", "re.IGNORECASE,"),
        "same_statement": source.replace(
            """        re.search(r"\\b(?:puts|p|pp)\\s+ENV(?!\\s*[.\\[])\\b", statement)
        or re.search(r"\\bENV\\.to_h\\b", statement)
""",
            """        not re.search(r"\\bENV\\.keys\\b", statement)
        and (
            re.search(r"\\b(?:puts|p|pp)\\s+ENV(?!\\s*[.\\[])\\b", statement)
            or re.search(r"\\bENV\\.to_h\\b", statement)
        )
""",
        ),
        "sudo": source.replace(
            'if wrapper in {"sudo", "xargs"}:',
            "if False:",
        ),
        "xargs": source.replace(
            "payload = _unwrap_wrapper_command(payload, wrapper)",
            "payload = None",
        ),
        "absolute": source.replace(
            "text = _normalize_command_path(text)", "text = text"
        ),
    }
    for name, command in cases.items():
        mutant_path = tmp_path / f"guard_{name}_mutant.py"
        mutant_path.write_text(mutations[name], encoding="utf-8")
        assert _run(command, mutant_path).returncode == 0, name
        assert _run(command).returncode == 2, name


def test_a5_04_new_payloads_never_emit_values(monkeypatch, capsys):
    hook = _load(_HOOK, "guard_env_new_payloads_no_leaks")
    payloads = [
        'python -c "import os; e = os.environ; print(e)" # X=SECRET',
        "python -c \"import os; print(f'{os.environ}')\" # SNTL_XYZ_9",
        "perl -e 'print %ENV' # X=SECRET",
        "ruby -e 'puts ENV' # SNTL_XYZ_9",
        'node -e "console.log(process.env)" # X=SECRET',
        "sudo -u runner printenv # SNTL_XYZ_9",
        "xargs printenv # X=SECRET",
        "/usr/bin/printenv # SNTL_XYZ_9",
    ]
    for command in payloads:
        monkeypatch.setattr(
            sys,
            "stdin",
            io.StringIO(
                json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})
            ),
        )
        with pytest.raises(SystemExit) as raised:
            hook.main()
        assert raised.value.code == 2
        _assert_no_leak(capsys.readouterr().err)


def test_c_05_diagnostic_does_not_echo_command_and_mutant_proves_it(tmp_path):
    command = "env | grep SNTL_XYZ_9"
    result = _run(command)
    assert result.returncode == 2
    _assert_no_leak(result.stderr.decode())

    source = _HOOK.read_text(encoding="utf-8")
    mutant_path = tmp_path / "guard_env_diag_mutant.py"
    mutant_source = source.replace(
        'print(f"guard_bash_env_dump: blocked env dump ({pattern})", file=sys.stderr)',
        'print(f"guard_bash_env_dump: blocked env dump ({pattern}) {_LAST_COMMAND}", file=sys.stderr)',
    )
    mutant_source = mutant_source.replace(
        "def _fail(pattern: str) -> int:",
        '_LAST_COMMAND = ""\n\ndef _fail(pattern: str) -> int:',
    )
    mutant_source = mutant_source.replace(
        'pattern = _detect(data["tool_input"]["command"])',
        'global _LAST_COMMAND\n    _LAST_COMMAND = data["tool_input"]["command"]\n    pattern = _detect(data["tool_input"]["command"])',
    )
    mutant_path.write_text(mutant_source, encoding="utf-8")
    mutant_result = _run(command, mutant_path)
    with pytest.raises(AssertionError):
        _assert_no_leak(mutant_result.stderr.decode())


def test_shell_dump_forms_and_safe_controls():
    blocked = [
        "declare -p",
        "export -p",
        "env -u NAME",
        "env --unset NAME",
        "env -C DIR",
        "env --chdir DIR",
        "time env",
        "exec printenv",
        "command set",
        "FOO=bar printenv",
        "(env)",
        'bash -c "printenv"',
        'sh -c "printenv"',
        'zsh -c "printenv"',
        'pwsh -Command "printenv"',
        'powershell -Command "printenv"',
        'cmd /c "printenv"',
        "cmd /c set",
        "bash -c printenv",
        "sh -c printenv",
        "bash -c printenv > f",
        'bash -c "printenv" > out',
        'bash -c "printenv" extra',
        'bash -lc "printenv"',
        'eval "printenv"',
        "eval printenv",
        "sudo printenv",
        "echo $(printenv)",
        "echo `printenv`",
    ]
    for command in blocked:
        assert _run(command).returncode == 2, command

    allowed = [
        "env -u NAME cmd",
        "env --unset NAME cmd",
        "env -C DIR cmd",
        "env --chdir DIR cmd",
        "FOO=bar echo hi",
        'bash -c "echo hi"',
        'sh -c "echo hi"',
        'pwsh -Command "echo hi"',
        'powershell -Command "echo hi"',
        'cmd /c "echo hi"',
        "cmd /c echo hi",
        "bash -c echo hi",
        "sh -c echo hi",
        'bash -c "echo hi" > out',
        'eval "echo hi"',
        "sudo echo hi",
        "echo $(date)",
        "echo `date`",
    ]
    for command in allowed:
        assert _run(command).returncode == 0, command


def test_c_03_mutation_proves_matching_table_has_teeth(tmp_path):
    mutant = tmp_path / "guard_bash_env_dump.py"
    source = _HOOK.read_text(encoding="utf-8")
    start = source.index("_PYTHON_DENY_PATTERNS = (")
    end = source.index("\n)\n", start) + 2
    mutant.write_text(
        source[:start] + "_PYTHON_DENY_PATTERNS = ()" + source[end:],
        encoding="utf-8",
    )
    payloads = [
        "printenv",
        "set",
        "Get-ChildItem Env:",
        "env",
        'python -c "import os; print(os.environ)"',
    ]
    assert any(_run(command, mutant).returncode == 0 for command in payloads)
    assert all(_run(command).returncode != 0 for command in payloads)


def test_c_04_wiring_and_real_settings(monkeypatch, tmp_path):
    import scripts.check_guard_wiring as cgw

    hook = tmp_path / ".agent" / "hooks" / "guard_bash_env_dump.py"
    hook.parent.mkdir(parents=True)
    shutil.copy2(_HOOK, hook)
    settings = tmp_path / ".claude" / "settings.json"
    settings.parent.mkdir()
    entry = _load(_ENTRY, "guard_env_entry")
    command = entry.canonical_command_for("guard_bash_env_dump.py")
    settings.write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": "Bash",
                            "hooks": [{"type": "command", "command": command}],
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    policy = tmp_path / "policy.yaml"
    baseline = tmp_path / "baseline.yaml"
    policy.write_text(
        "known_unwired: {}\nextra_guards: {}\nwired_via: {}\n", encoding="utf-8"
    )
    baseline.write_text("wired_baseline: {}\n", encoding="utf-8")
    monkeypatch.setattr(cgw, "POLICY_PATH", policy)
    monkeypatch.setattr(cgw, "BASELINE_PATH", baseline)
    assert cgw.main(["--motor-root", str(tmp_path)]) == 0
    settings.write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": "Bash",
                            "hooks": [
                                {"type": "command", "command": "missing-command"}
                            ],
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    assert cgw.main(["--motor-root", str(tmp_path)]) == 1
    real = json.loads((_ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))
    bash_groups = [
        group for group in real["hooks"]["PreToolUse"] if group["matcher"] == "Bash"
    ]
    commands = {hook["command"] for group in bash_groups for hook in group["hooks"]}
    assert entry.canonical_command_for("guard_bash_env_dump.py") in commands
    assert entry.canonical_command_for("pretooluse_bash_wait_guard.py") in commands


def test_c_05_never_reads_or_leaks_values(monkeypatch, tmp_path, capsys):
    (tmp_path / ".env").write_text("X=SECRET", encoding="utf-8")
    (tmp_path / "privada").mkdir()
    (tmp_path / "privada" / "x.txt").write_text("X=SECRET", encoding="utf-8")
    real_open = builtins.open
    real_path_open = Path.open
    real_read_text = Path.read_text
    real_read_bytes = Path.read_bytes

    def guarded_open(file, *args, **kwargs):
        if ".env" in str(file) or "privada" in str(file):
            raise AssertionError("forbidden file read")
        return real_open(file, *args, **kwargs)

    def reject_path_access(path, *args, **kwargs):
        if ".env" in str(path) or "privada" in str(path):
            raise AssertionError("forbidden file read")
        return real_path_open(path, *args, **kwargs)

    def reject_read_text(path, *args, **kwargs):
        if ".env" in str(path) or "privada" in str(path):
            raise AssertionError("forbidden file read")
        return real_read_text(path, *args, **kwargs)

    def reject_read_bytes(path, *args, **kwargs):
        if ".env" in str(path) or "privada" in str(path):
            raise AssertionError("forbidden file read")
        return real_read_bytes(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", guarded_open)
    monkeypatch.setattr(Path, "open", reject_path_access)
    monkeypatch.setattr(Path, "read_text", reject_read_text)
    monkeypatch.setattr(Path, "read_bytes", reject_read_bytes)
    hook = _load(_HOOK, "guard_env_no_reads")
    payloads = [
        "printenv",
        "set",
        "Get-ChildItem Env:",
        "env",
        'python -c "import os; print(os.environ)"',
    ]
    for command in payloads:
        monkeypatch.setattr(
            sys,
            "stdin",
            io.StringIO(
                json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})
            ),
        )
        with pytest.raises(SystemExit) as raised:
            hook.main()
        assert raised.value.code == 2
        _assert_no_leak(capsys.readouterr().err)
    with pytest.raises(AssertionError):
        _assert_no_leak("X=SECRET")


def test_malformed_payload_and_non_bash():
    malformed = subprocess.run(
        [sys.executable, str(_HOOK)], input=b"{", capture_output=True, cwd=_ROOT
    )
    assert malformed.returncode == 2
    assert _run("printenv", _HOOK).returncode == 2
    non_bash = subprocess.run(
        [sys.executable, str(_HOOK)],
        input=json.dumps(
            {"tool_name": "Read", "tool_input": {"command": "printenv"}}
        ).encode(),
        capture_output=True,
        cwd=_ROOT,
    )
    assert non_bash.returncode == 0
