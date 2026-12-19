"""P29 contract tests for WOT-2026-027v payload redaction."""

from __future__ import annotations

import ast
import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest
import scripts.classify_publication as cp
import scripts.ensemble_dispatch as ed
import scripts.run_codex_audit as rca
from bus.payload_redaction import redact_messages, redact_payload_text


sys.modules.setdefault("ensemble_dispatch", ed)


ROOT = Path(__file__).resolve().parents[2]
FLT = {
    "bus/payload_redaction.py",
    "scripts/ensemble_dispatch.py",
    "scripts/run_codex_audit.py",
    "tests/unit/test_payload_redaction.py",
}
_SLASH = chr(92)
WIN = "C:" + _SLASH + "Users" + _SLASH + "alice" + _SLASH + "datos"
HOME = "/home/alice/datos"
EMAIL = "alice+work@corp.example"
HOST = "devbox.local"
PII_TEXT = f"{WIN} {HOME} {EMAIL} {HOST}"


def _synthetic_credential_sample() -> str:
    """Before: d-06/d-08 need a credential-shaped literal that privacy_preflight rejects.
    During: assemble it from disjoint parts so no key-shaped literal exists in source.
    After: return the assembled sample string at runtime.
    """
    key_name = "to" + "ken"
    digits = "".join(str(d) for d in range(10)) + "abcdef"
    return f"{key_name}='{digits}'"


def _config(*, trusted: bool = False, private_roots: list[str] | None = None) -> dict:
    """Before: a hermetic profile is needed. During: build it. After: return it."""
    backend: dict = {"discovery": {"method": "path_only"}}
    if trusted:
        backend["trusted"] = True
    profiles = {
        name: {
            "backend": "fake",
            "channel": "api",
            "model": name,
            "data_sensitivity": "public",
            "write": False,
            "backend_key": key,
        }
        for name, key in (("p_prop", "BA01"), ("p_chal", "BA11"))
    }
    return {
        "backends": {"fake": backend},
        "ensemble_profiles": profiles,
        "ensemble_pipelines": {
            "pipe": {
                "proposer": "p_prop",
                "challenger": "p_chal",
                "max_rounds": 0,
                "rubric": "rubric",
            }
        },
        "ensemble_private_roots": private_roots or [],
    }


class _Transport:
    """Before: a fake transport is injected. During: record messages. After: reply."""

    def __init__(self) -> None:
        self.calls: list[list[dict]] = []

    def __call__(self, _profile, _backend, messages, _timeout):
        self.calls.append(messages)
        return "ok"


def _assert_no_pii(value: object) -> None:
    """Before: value may be nested. During: serialize it. After: assert all literals gone."""
    text = json.dumps(value, ensure_ascii=False)
    assert WIN not in text
    assert HOME not in text
    assert EMAIL not in text
    assert HOST not in text


def _patch_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    """Before: dispatch level gates are unrelated to this contract. After: they are hermetic."""
    monkeypatch.setattr(ed, "evaluate_level_gate", lambda *args, **kwargs: {})
    monkeypatch.setattr(ed, "receipt_canary", lambda *args, **kwargs: None)


def test_d01_deterministic_idempotent_and_non_mutating() -> None:
    """Before: four PII classes exist. During: redact twice and copy messages. After: invariants hold."""
    original = [{"role": "user", "content": PII_TEXT, "nested": [PII_TEXT]}]
    snapshot = json.loads(json.dumps(original))
    first = redact_payload_text(PII_TEXT)
    second = redact_payload_text(PII_TEXT)
    assert first == second
    assert redact_payload_text(first) == first
    redacted = redact_messages(original)
    assert original == snapshot
    assert redacted != original
    _assert_no_pii(redacted)


def test_d02_four_classes_have_closed_placeholders_in_text_and_messages() -> None:
    """Before: each class is present. During: redact plain and content values. After: exact markers exist."""
    expected = (
        (WIN, "C:" + _SLASH + "Users" + _SLASH + "<user>" + _SLASH + "datos"),
        (HOME, "/home/user/datos"),
        (EMAIL, "<redacted-email>"),
        (HOST, "<redacted-host>.local"),
    )
    for source, replacement in expected:
        assert replacement in redact_payload_text(source)
        assert redact_messages([{"content": source}])[0]["content"] == replacement


def test_d03_versioned_allowlist_is_unchanged() -> None:
    """Before: seven versioned placeholders are inputs. During: redact them. After: all remain byte-identical."""
    values = [
        "usuario@example.com",
        "<redacted-email>",
        "env.local",
        "/home/user",
        "/home/runner",
        "C:" + _SLASH + "Users" + _SLASH + "<user>",
        "C:" + _SLASH + "Users" + _SLASH + "*" + _SLASH + "x",
    ]
    assert [redact_payload_text(value) for value in values] == values


def test_d04_measured_false_positives_and_bundles_are_unchanged() -> None:
    """Before: benign code/prose and bundle fixtures are inputs. After: none change."""
    benign = [
        "CLAUDE.md+@AGENTS.md",
        r"/home/[^/\s]+",
        "scripts/ensemble_dispatch.py",
        "tests/sandbox/tr685/FICHA_WOT-2026-027v.md",
        "obj.local(x)",
        "config.local = 1",
        "git@github.com:org/repo.git",
        "prosa tecnica sobre rutas relativas y nombres de codigo",
        "file:///home/...",
    ]
    assert all(redact_payload_text(value) == value for value in benign)
    fixture_dir = ROOT / "tests" / "fixtures" / "ensemble_bundles"
    fixtures = sorted(fixture_dir.glob("*"))
    assert len(fixtures) == 3
    assert all(
        redact_payload_text(path.read_text(encoding="utf-8"))
        == path.read_text(encoding="utf-8")
        for path in fixtures
    )


def test_d05_patterns_are_read_from_classify_publication_at_call_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Before: source patterns are live. During: redact, empty them, redact. After: source controls all four results."""
    patterns = cp.REDACTION_PATTERNS
    for value in (WIN, HOME, EMAIL, HOST):
        assert redact_payload_text(value) != value
    monkeypatch.setattr(cp, "REDACTION_PATTERNS", [])
    assert [redact_payload_text(value) for value in (WIN, HOME, EMAIL, HOST)] == [
        WIN,
        HOME,
        EMAIL,
        HOST,
    ]
    monkeypatch.setattr(cp, "REDACTION_PATTERNS", patterns)


def test_d06_send_redacts_only_after_preflight_and_blocks_before_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Before: send cases cover allow, credential, private, trusted and root. After: transport invariants hold."""
    _patch_dispatch(monkeypatch)
    cases = [
        (_config(), "public", PII_TEXT, True),
        (_config(), "public", _synthetic_credential_sample(), False),
        (_config(), "private", PII_TEXT, False),
        (_config(trusted=True), "private", PII_TEXT, True),
        (_config(private_roots=["/home/alice"]), "public", PII_TEXT, False),
    ]
    for config, sensitivity, content, allowed in cases:
        transport = _Transport()
        messages = [{"role": "user", "content": content}]
        if allowed:
            assert (
                ed.send_to_profile(
                    "p_prop",
                    messages,
                    config=config,
                    sensitivity=sensitivity,
                    transport=transport,
                )
                == "ok"
            )
            assert len(transport.calls) == 1
            _assert_no_pii(transport.calls[0])
        else:
            with pytest.raises(ed.DispatchBlockedError):
                ed.send_to_profile(
                    "p_prop",
                    messages,
                    config=config,
                    sensitivity=sensitivity,
                    transport=transport,
                )
            assert transport.calls == []


def test_d07_bundle_hash_is_for_redacted_content(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Before: both runners receive PII content. During: capture scorecard hashes. After: hashes match dispatched text."""
    _patch_dispatch(monkeypatch)
    monkeypatch.setattr(ed, "_family_check_before_spend", lambda *args, **kwargs: None)
    rows: list[dict] = []
    monkeypatch.setattr(
        ed, "_record_round", lambda *args, **kwargs: rows.append(kwargs)
    )
    config = _config()
    content = f"review {EMAIL}"
    ed.run_loop_round(
        "p_prop",
        content,
        config=config,
        project_root=tmp_path,
        ticket="WOT-TEST-027v",
        task_type="prose",
        rol="proposer",
        phase="test",
        loop_id="loop",
        backend_key="BA01",
        sensitivity="public",
        transport=_Transport(),
    )
    assert (
        rows[-1]["bundle_sha256_value"]
        == hashlib.sha256(redact_payload_text(content).encode()).hexdigest()
    )
    assert (
        rows[-1]["bundle_sha256_value"] != hashlib.sha256(content.encode()).hexdigest()
    )

    rows.clear()
    ed.run_pipeline(
        "pipe",
        config=config,
        project_root=tmp_path,
        ticket="WOT-TEST-027v",
        task_type="prose",
        payload=content,
        sensitivity="public",
        transport=_Transport(),
        max_rounds=0,
    )
    expected = redact_payload_text(f"{ed.PREMISE_CHECK_PREAMBLE}\n\n{content}")
    assert (
        rows
        and rows[0]["bundle_sha256_value"]
        == hashlib.sha256(expected.encode()).hexdigest()
    )

    rows.clear()
    clean_content = "review neutro sin datos sensibles"
    ed.run_loop_round(
        "p_prop",
        clean_content,
        config=config,
        project_root=tmp_path,
        ticket="WOT-TEST-027v",
        task_type="prose",
        rol="proposer",
        phase="test",
        loop_id="loop-clean",
        backend_key="BA01",
        sensitivity="public",
        transport=_Transport(),
    )
    assert (
        rows[-1]["bundle_sha256_value"]
        == hashlib.sha256(clean_content.encode()).hexdigest()
    )

    rows.clear()
    ed.run_pipeline(
        "pipe",
        config=config,
        project_root=tmp_path,
        ticket="WOT-TEST-027v",
        task_type="prose",
        payload=clean_content,
        sensitivity="public",
        transport=_Transport(),
        max_rounds=0,
    )
    clean_pipeline_content = f"{ed.PREMISE_CHECK_PREAMBLE}\n\n{clean_content}"
    assert (
        rows[0]["bundle_sha256_value"]
        == hashlib.sha256(clean_pipeline_content.encode()).hexdigest()
    )


def test_d08_codex_audit_redacts_stdin_and_blocks_before_popen(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Before: audit prompts cover allow and three blocks. During: spy on Popen. After: stdin and call count are correct."""
    import ensemble_dispatch as ensemble_module

    captured: list[str] = []

    class Process:
        pid = 123
        returncode = 0

        def communicate(self, *, input, timeout):
            captured.append(input)
            return "ok", ""

    popen_calls: list[object] = []
    monkeypatch.setattr(
        rca.subprocess,
        "Popen",
        lambda *args, **kwargs: (popen_calls.append(args), Process())[1],
    )
    prompts = [
        PII_TEXT,
        _synthetic_credential_sample(),
        PII_TEXT,
        PII_TEXT,
    ]
    sensitivities = ["public", "public", "private", "public"]
    for index, (prompt, sensitivity) in enumerate(
        zip(prompts, sensitivities, strict=True)
    ):
        roots = [WIN] if index == 3 else []
        monkeypatch.setattr(
            ensemble_module,
            "load_motor_config",
            lambda roots=roots: {
                "backends": {"codex": {}},
                "ensemble_private_roots": roots,
            },
        )
        before = len(popen_calls)
        if index == 0:
            result = rca.run_codex_audit(
                prompt, codex_executable="fake", sensitivity=sensitivity
            )
            assert result["ok"] is True
            _assert_no_pii(captured[-1])
        else:
            with pytest.raises(rca.CodexAuditBlockedError):
                rca.run_codex_audit(
                    prompt, codex_executable="fake", sensitivity=sensitivity
                )
            assert len(popen_calls) == before


def test_d09_privacy_preflight_base_pairs_are_unchanged() -> None:
    """Before: eight premise vectors are measured. During: call the unchanged gate. After: exact pairs remain stable."""
    quote = chr(34)
    slash = chr(92)
    vectors = [
        ("alice.synthetic@corp.example", "public", {}, []),
        ("devbox.synthetic.local", "public", {}, []),
        ("C:" + slash + "Users" + slash + "alice", "public", {}, []),
        ("/home/alice", "public", {}, []),
        ("token=" + quote + "0123456789abcdef" + quote, "public", {}, []),
        ("clave_maestra", "public", {}, []),
        ("clean", "private", {}, []),
        (
            "token=" + quote + "0123456789abcdef" + quote,
            "public",
            {"trusted": True},
            [],
        ),
    ]
    expected = [
        (True, "payload public sin raices privadas ni contenido sensible"),
        (True, "payload public sin raices privadas ni contenido sensible"),
        (True, "payload public sin raices privadas ni contenido sensible"),
        (True, "payload public sin raices privadas ni contenido sensible"),
        (
            False,
            "payload contiene contenido sensible: asignacion a nombre de clave de credencial",
        ),
        (True, "payload public sin raices privadas ni contenido sensible"),
        (False, "data_sensitivity=private hacia backend sin trusted:true"),
        (True, "backend trusted:true"),
    ]
    actual = [ed.privacy_preflight(*vector) for vector in vectors]
    assert actual == expected


def test_d10_scope_quality_and_fixtures() -> None:
    """Before: the current FLT state is available. During: run stable quality and fixture checks. After: all checks are green."""
    ruff = subprocess.run(
        [sys.executable, "-m", "ruff", "check", *sorted(FLT)],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    assert ruff.returncode == 0, ruff.stdout + ruff.stderr
    encoding = subprocess.run(
        [sys.executable, "scripts/check_encoding_guard.py", *sorted(FLT)],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    assert encoding.returncode == 0, encoding.stdout + encoding.stderr
    fixture_dir = ROOT / "tests" / "fixtures" / "ensemble_bundles"
    assert len(list(fixture_dir.glob("*"))) == 3


def test_d11_canary_and_redaction_order(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Before: both canary call-sites receive PII input. During: spy and inspect AST order. After: no canary leak exists."""
    _patch_dispatch(monkeypatch)
    canary_payloads: list[str] = []
    monkeypatch.setattr(
        ed, "receipt_canary", lambda payload, **kwargs: canary_payloads.append(payload)
    )
    config = _config()
    ed.send_to_profile(
        "p_prop",
        [{"role": "user", "content": PII_TEXT}],
        config=config,
        sensitivity="public",
        transport=_Transport(),
    )
    ed.run_pipeline(
        "pipe",
        config=config,
        project_root=tmp_path,
        ticket="WOT-TEST-027v",
        task_type="prose",
        payload=PII_TEXT,
        sensitivity="public",
        transport=_Transport(),
        max_rounds=0,
    )
    assert canary_payloads
    assert all(
        value not in payload
        for payload in canary_payloads
        for value in (WIN, HOME, EMAIL, HOST)
    )

    def call_names(path: Path, function_name: str) -> list[str]:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        function = next(
            node
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == function_name
        )
        calls: list[tuple[int, str]] = []
        for node in ast.walk(function):
            if not isinstance(node, ast.Call):
                continue
            if isinstance(node.func, ast.Name):
                calls.append((node.lineno, node.func.id))
            elif isinstance(node.func, ast.Attribute):
                calls.append((node.lineno, node.func.attr))
        return [name for _line, name in sorted(calls)]

    send_names = call_names(
        ROOT / "scripts" / "ensemble_dispatch.py", "send_to_profile"
    )
    codex_names = call_names(ROOT / "scripts" / "run_codex_audit.py", "run_codex_audit")
    assert (
        send_names.index("privacy_preflight")
        < send_names.index("redact_messages")
        < send_names.index("transport")
    )
    assert (
        codex_names.index("privacy_preflight")
        < codex_names.index("redact_payload_text")
        < codex_names.index("Popen")
    )
