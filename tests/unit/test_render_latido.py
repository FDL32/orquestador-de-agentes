import hashlib
import io
import json
import os
import re
import subprocess
import sys
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path

import pytest
import scripts.flight.render_latido as render_latido_module
from scripts.flight.check_latido_alert_wiring import tokenize
from scripts.flight.flight_stall_check import QUOTA_NAME
from scripts.flight.render_latido import (
    _main,
    _template_reset_block,
    _validate_reset_blocks,
    reduce_roster,
)


ROOT = Path(__file__).parents[2]
PREDECESSOR = ROOT / "tests/fixtures/render_latido/latido_predecesor.md"
SUCCESSOR = ROOT / "tests/fixtures/render_latido/latido_sucesor.md"
ROSTER = ROOT / "tests/fixtures/render_latido/flight_roster.json"
LATIDO_TEMPLATE = ROOT / "prompts/vuelo_pilares_templates/LATIDO_PLANTILLA.md"


def _complete_quota_command(tmp_path: Path) -> str:
    """Construye el comando de cupo completo usado por los renders positivos."""
    return (
        f"{Path(sys.executable).as_posix()} "
        f"{(ROOT / 'scripts/flight/quota_tick.py').as_posix()} "
        f"--flight-dir {(tmp_path / 'flight').as_posix()} "
        f"--monitor {(tmp_path / 'monitor.ps1').as_posix()} "
        f"--probe {(tmp_path / 'probe.json').as_posix()} "
        f"--codex-home {(tmp_path / 'codex-home').as_posix()}"
    )


def _materialize_handoff_manifest(flight_dir: Path) -> Path:
    """Create the one UTC-dated manifest required by handoff rendering.

    Before: ``flight_dir`` is an isolated temporary flight directory.
    During: create its design directory and materialize today's manifest.
    After: return the exact path consumed by ``render_handoff_template``.
    """
    design_dir = flight_dir / "diseno"
    design_dir.mkdir(parents=True, exist_ok=True)
    date_utc = datetime.now(timezone.utc).strftime("%Y%m%d")
    manifest = design_dir / f"MANIFIESTO_ARRANQUE_ROLES_{date_utc}.md"
    manifest.write_text("# Fixture manifest\n", encoding="utf-8", newline="\n")
    return manifest


def test_reset_recipe_has_one_versioned_block_per_role_and_two_code_orders() -> None:
    """WOT-2026-394b: both role recipes are executable and distinct."""

    template = LATIDO_TEMPLATE.read_text(encoding="utf-8")
    assert _validate_reset_blocks(template) == []
    coordinator = _template_reset_block("coordinadora")
    supervisor = _template_reset_block("supervisora")
    assert coordinator != supervisor
    assert coordinator.count("next_reset_runat.py") == 2
    assert supervisor.count("next_reset_runat.py") == 2
    assert template.count("<!-- LATIDO_RESET_BLOCK_VERSION: 1 -->") == 1
    assert template.count("<!-- LATIDO_RESET_BLOCK_SUPERVISORA_VERSION: 1 -->") == 1


def test_reset_recipe_mutant_without_code_order_is_rejected() -> None:
    """WOT-2026-394b: prose mentioning reset does not satisfy the recipe."""

    template = LATIDO_TEMPLATE.read_text(encoding="utf-8")
    order = "    {{PYTHON}} {{MOTOR_ROOT}}/scripts/flight/next_reset_runat.py"
    mutated = template.replace(order + " --account", " --account", 1)
    mutated = mutated.replace(
        "    <!-- END LATIDO_RESET_BLOCK_VERSION: 1 -->",
        "    reset producer next_reset_runat.py\n"
        "    <!-- END LATIDO_RESET_BLOCK_VERSION: 1 -->",
        1,
    )
    assert _validate_reset_blocks(mutated)


def test_reset_recipe_mutant_with_renamed_contract_key_is_rejected() -> None:
    """WOT-2026-394b a-02: renombrar una clave JSON rompe la receta."""

    template = LATIDO_TEMPLATE.read_text(encoding="utf-8")
    mutated = template.replace(
        "reset_fuente, proxima_comprobacion.",
        "reset_fuente, proxima_revisada.",
        1,
    )
    assert _validate_reset_blocks(mutated)


def _from_template_roster(tmp_path: Path, *, role_key: str = "orquestador") -> Path:
    """Return a production-shaped roster fixture path for template rendering.

    Before: the shared fixture contains UUID-shaped thread identifiers and the
    historical ``orquestador`` compatibility key.
    During: replace identities with launch-shaped identifiers and optionally
    rename the coordinator compatibility key in a temporary JSON file.
    After: return a path whose JSON has the live roster shape required by D1.
    """

    roster = json.loads(ROSTER.read_text(encoding="utf-8"))
    hex_ids = {
        "orquestador": "a" * 64,
        "supervisor": "b" * 64,
        "contexto": "c" * 64,
    }
    roles = roster["active_roles"]
    roles["orquestador"]["threadId"] = f"mcp:launch:{hex_ids['orquestador']}"
    roles["supervisor"]["threadId"] = f"mcp:launch:{hex_ids['supervisor']}"
    roster["cadena_contexto"][0]["threadId"] = f"mcp:launch:{hex_ids['contexto']}"
    if role_key == "coordinadora":
        roles[role_key] = roles.pop("orquestador")
    path = tmp_path / f"flight-roster-{role_key}.json"
    path.write_text(json.dumps(roster), encoding="utf-8", newline="\n")
    return path


def _from_template_args(
    tmp_path: Path,
    roster: Path,
    out: Path,
    *,
    role: str = "coordinadora",
    template: Path = LATIDO_TEMPLATE,
    powershell: str = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
    comando_cupo_opcional: str = "",
) -> list[str]:
    """Build the complete explicit D2 command-line argument set.

    Before: ``roster`` and ``out`` identify the invocation's input and output.
    During: provide every non-roster marker as an explicit flag, including the
    PowerShell value (absolute by default, overridable by callers that need a
    bare basename to exercise the d-03 mutant) and both heartbeat destinations.
    After: return arguments ready to append to the renderer command.
    """

    return [
        "--from-template",
        "--template",
        str(template),
        "--roster",
        str(roster),
        "--rol",
        role,
        "--vuelo-id",
        "vuelo-20261026b",
        "--motor-root",
        str(ROOT),
        "--flight-dir",
        str(tmp_path / "flight"),
        "--ops-dir",
        str(tmp_path / "ops"),
        "--backlog",
        str(tmp_path / "backlog.md"),
        "--python",
        sys.executable,
        "--powershell",
        powershell,
        "--latido-coordinadora",
        str(tmp_path / "latido-coordinadora.md"),
        "--latido-supervisora",
        str(tmp_path / "latido-supervisora.md"),
        "--cadencia-min",
        "5",
        "--comando-cupo-opcional",
        comando_cupo_opcional,
        "--out",
        str(out),
    ]


def _run_from_template(tmp_path: Path, roster: Path, out: Path, **kwargs: object):
    """Run the renderer in the new template mode.

    Before: ``kwargs`` optionally selects the role or test template.
    During: invoke the production CLI through the current Python interpreter.
    After: return the completed subprocess result for rc/output assertions.
    """

    command = [
        sys.executable,
        str(ROOT / "scripts/flight/render_latido.py"),
        *_from_template_args(tmp_path, roster, out, **kwargs),
    ]
    return subprocess.run(command, capture_output=True, check=False)


def test_handoff_generator_renders_canonical_template(tmp_path: Path) -> None:
    """232p: generate the exact handoff from flight-derived identities."""
    flight_dir = tmp_path / "flight" / "vuelo-fixture"
    _materialize_handoff_manifest(flight_dir)
    out = tmp_path / "HANDOFF.md"
    command = [
        sys.executable,
        str(ROOT / "scripts/flight/render_latido.py"),
        "--handoff",
        "--fl-dir",
        str(flight_dir),
        "--in-code",
        "CO-11",
        "--motor-root",
        str(ROOT),
        "--out",
        str(out),
    ]

    result = subprocess.run(command, capture_output=True, check=False)

    assert result.returncode == 0, result.stdout.decode("utf-8")
    rendered = out.read_text(encoding="utf-8")
    assert "vuelo-fixture" in rendered
    assert "CO-11" in rendered
    assert "{{" not in rendered and "}}" not in rendered


def test_handoff_generator_missing_declared_marker_fails_without_writing(
    tmp_path: Path,
) -> None:
    """232p: an incomplete handoff marker declaration is fail-closed."""
    template = tmp_path / "handoff-missing-marker.md"
    source = (ROOT / "prompts/vuelo_pilares_templates/HANDOFF_PLANTILLA.md").read_text(
        encoding="utf-8"
    )
    template.write_text(source.replace(" {{MOTOR_ROOT}}", "", 1), encoding="utf-8")
    out = tmp_path / "HANDOFF.md"
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/flight/render_latido.py"),
            "--handoff",
            "--template",
            str(template),
            "--fl-dir",
            str(tmp_path / "flight" / "vuelo-fixture"),
            "--in-code",
            "CO-11",
            "--motor-root",
            str(ROOT),
            "--out",
            str(out),
        ],
        capture_output=True,
        check=False,
    )

    assert result.returncode != 0
    assert not out.exists()


def test_handoff_generator_derives_vuelo_id_from_resolved_flight_dir(
    tmp_path: Path,
) -> None:
    """232p: an unresolved --fl-dir (dotted segments) still yields the real name.

    P34 round-2 MENOR finding (DeepSeek, 2026-12-17): VUELO_ID used
    ``Path(flight_dir).name`` without resolving first, so a caller-supplied
    ``.``/``..`` segment produced an empty or wrong VUELO_ID, diverging from
    the resolved FLIGHT_DIR marker on the same render. Resolving before
    taking ``.name`` keeps both markers consistent for any input form.
    """
    flight_dir = tmp_path / "flight" / "vuelo-fixture"
    flight_dir.mkdir(parents=True)
    _materialize_handoff_manifest(flight_dir)
    unresolved = flight_dir / "nested" / ".."
    out = tmp_path / "HANDOFF.md"
    command = [
        sys.executable,
        str(ROOT / "scripts/flight/render_latido.py"),
        "--handoff",
        "--fl-dir",
        str(unresolved),
        "--in-code",
        "CO-11",
        "--motor-root",
        str(ROOT),
        "--out",
        str(out),
    ]

    result = subprocess.run(command, capture_output=True, check=False)

    assert result.returncode == 0, result.stdout.decode("utf-8")
    rendered = out.read_text(encoding="utf-8")
    vuelo_id_line = next(
        line for line in rendered.splitlines() if line.startswith("0. Identifica")
    )
    assert vuelo_id_line == "0. Identifica el vuelo vuelo-fixture y el receptor CO-11."


def _run_wiring_gate(roster: Path, coordinator: Path, supervisor: Path):
    """Run the production wiring gate against two rendered heartbeats.

    Before: ``roster`` and both role-specific heartbeat files are materialized.
    During: invoke the same CLI used by the flight heartbeat with the current
    motor root, pinning ``--python-exe`` to the interpreter that rendered the
    heartbeats under test so the gate never resolves a different one via
    ``FLIGHT_PYTHON``/``.venv``, preserving subprocess boundaries and the
    literal return code.
    After: return the completed gate process for positive and negative controls.
    """

    command = [
        sys.executable,
        str(ROOT / "scripts/flight/check_latido_alert_wiring.py"),
        "--roster-path",
        str(roster),
        "--latido-file",
        f"coordinadora={coordinator}",
        "--latido-file",
        f"supervisora={supervisor}",
        "--motor-root",
        str(ROOT),
        "--python-exe",
        sys.executable,
    ]
    return subprocess.run(command, capture_output=True, check=False)


def _run_parity_gate(role: str, latido: Path):
    """Run the production parity-only gate against one rendered heartbeat.

    Before: ``role`` identifies the rendered heartbeat and ``latido`` is a real
    output from ``render_latido.py --from-template`` or one of its mutants.
    During: invoke the checker subprocess with its real ``--parity`` path and
    the motor root used by this test module.
    After: return the completed checker process with its literal return code.
    """

    command = [
        sys.executable,
        str(ROOT / "scripts/flight/check_latido_alert_wiring.py"),
        "--motor-root",
        str(ROOT),
        "--parity",
        "--latido-file",
        f"{role}={latido}",
    ]
    return subprocess.run(command, capture_output=True, check=False)


@pytest.mark.parametrize("role_key", ["orquestador", "coordinadora"])
@pytest.mark.parametrize("role", ["coordinadora", "supervisora"])
def test_from_template_d01_renders_both_roles_and_roster_keys(
    tmp_path: Path, role_key: str, role: str
) -> None:
    """D1: render both requested roles from either roster compatibility key."""

    roster = _from_template_roster(tmp_path, role_key=role_key)
    out = tmp_path / f"latido-{role_key}-{role}.md"

    result = _run_from_template(tmp_path, roster, out, role=role)

    output = result.stdout.decode("utf-8")
    assert result.returncode == 0, output
    rendered = out.read_text(encoding="utf-8")
    assert rendered.splitlines()[0] == "ESTADO: VIGENTE"
    assert re.match(r"^\s*<!--\s*GENERADO\b.*-->\s*$", rendered.splitlines()[1])
    assert hashlib.sha256(LATIDO_TEMPLATE.read_bytes()).hexdigest()[:12] in rendered
    assert hashlib.sha256(roster.read_bytes()).hexdigest()[:12] in rendered
    assert "{{" not in rendered
    assert "}}" not in rendered


@pytest.mark.parametrize("role", ["coordinadora", "supervisora"])
def test_from_template_renders_complete_quota_command_in_both_tick_blocks(
    tmp_path: Path, role: str
) -> None:
    """WOT-2026-399e e-10: el proveedor llega al bloque del puesto solicitado.

    Before: the real template and a complete quota command are available.
    During: render each role and inspect only its versioned tick section.
    After: exactly one role tick block remains, with one complete quota order.
    """
    roster = _from_template_roster(tmp_path)
    out = tmp_path / f"latido-{role}.md"
    command = _complete_quota_command(tmp_path)

    result = _run_from_template(
        tmp_path, roster, out, role=role, comando_cupo_opcional=command
    )

    assert result.returncode == 0, result.stdout.decode("utf-8")
    rendered = out.read_text(encoding="utf-8")
    markers = {
        "coordinadora": (
            "<!-- LATIDO_TICK_BLOCK_VERSION: 2 -->",
            "<!-- END LATIDO_TICK_BLOCK_VERSION: 2 -->",
        ),
        "supervisora": (
            "<!-- LATIDO_TICK_BLOCK_SUPERVISORA_VERSION: 1 -->",
            "<!-- END LATIDO_TICK_BLOCK_SUPERVISORA_VERSION: 1 -->",
        ),
    }
    start, end = markers[role]
    other_start, other_end = markers[
        "supervisora" if role == "coordinadora" else "coordinadora"
    ]
    assert rendered.count(start) == 1
    assert rendered.count(end) == 1
    assert rendered.count(other_start) == 0
    assert rendered.count(other_end) == 0
    block = rendered.split(start, 1)[1].split(end, 1)[0]
    quota_lines = [line for line in block.splitlines() if "quota_tick.py" in line]
    assert len(quota_lines) == 1
    assert all(
        flag in quota_lines[0]
        for flag in ("--flight-dir", "--monitor", "--probe", "--codex-home")
    )
    assert "ORDEN NO VALIDADA" not in rendered


@pytest.mark.parametrize("role", ["coordinadora", "supervisora"])
def test_from_template_preamble_passes_real_parity_and_rejects_mutants(
    tmp_path: Path, role: str
) -> None:
    """WOT-2026-502: parity accepts only the generated preamble shape.

    Before: the canonical template, roster, and production checker are available.
    During: render one heartbeat, run real parity, then replace or remove the
    generated line and run the same checker against each mutated artifact.
    After: the canonical artifact returns rc 0 and both preamble mutants return
    rc 1 with the checker reporting the forbidden preamble form.
    """

    roster = _from_template_roster(tmp_path)
    out = tmp_path / "latido-coordinadora.md"
    result = _run_from_template(
        tmp_path,
        roster,
        out,
        role=role,
        comando_cupo_opcional=_complete_quota_command(tmp_path),
    )
    assert result.returncode == 0, result.stdout.decode("utf-8")
    rendered = out.read_text(encoding="utf-8")
    lines = rendered.splitlines(keepends=True)
    generated_line = lines[1]
    template_sha12 = hashlib.sha256(LATIDO_TEMPLATE.read_bytes()).hexdigest()[:12]
    roster_sha12 = hashlib.sha256(roster.read_bytes()).hexdigest()[:12]
    assert template_sha12 in generated_line
    assert str(LATIDO_TEMPLATE) in generated_line
    assert roster_sha12 in generated_line
    assert str(roster) in generated_line
    assert f"rol={role}" in generated_line
    assert "render_latido.py --from-template" in generated_line

    positive = _run_parity_gate(role, out)
    positive_output = positive.stdout.decode(
        "utf-8", errors="replace"
    ) + positive.stderr.decode("utf-8", errors="replace")
    assert positive.returncode == 0, positive_output
    assert "parity-check: OK" in positive_output

    old_source = (
        f"Fuente: plantilla={LATIDO_TEMPLATE} sha12={template_sha12}; "
        f"roster={roster} sha12={roster_sha12}; rol={role}; "
        "comando=render_latido.py --from-template\n"
    )
    old_source_path = tmp_path / "latido-mutant-old-source.md"
    old_source_path.write_text(
        "".join([*lines[:1], old_source, *lines[2:]]), encoding="utf-8"
    )
    old_source_result = _run_parity_gate(role, old_source_path)
    old_source_output = old_source_result.stdout.decode(
        "utf-8", errors="replace"
    ) + old_source_result.stderr.decode("utf-8", errors="replace")
    assert old_source_result.returncode == 1, old_source_output
    assert "forma no permitida" in old_source_output

    missing_generated_path = tmp_path / "latido-mutant-missing-generated.md"
    missing_generated_path.write_text("".join(lines[:1] + lines[2:]), encoding="utf-8")
    missing_generated_result = _run_parity_gate(role, missing_generated_path)
    missing_generated_output = missing_generated_result.stdout.decode(
        "utf-8", errors="replace"
    ) + missing_generated_result.stderr.decode("utf-8", errors="replace")
    assert missing_generated_result.returncode == 1, missing_generated_output
    assert "forma no permitida" in missing_generated_output


def test_tick_order_missing_required_flag_is_marked_instead_of_emitted(
    tmp_path: Path,
) -> None:
    """WOT-2026-399a h-01: mark a tick order missing a required flag."""

    roster = _from_template_roster(tmp_path)
    template = tmp_path / "missing-flag-template.md"
    source = LATIDO_TEMPLATE.read_text(encoding="utf-8")
    template.write_text(
        source.replace(
            "flight_stall_check.py --ops-dir {{OPS_DIR}} --flight-dir {{FLIGHT_DIR}}",
            "flight_stall_check.py --ops-dir {{OPS_DIR}}",
            1,
        ),
        encoding="utf-8",
    )
    out = tmp_path / "latido.md"

    result = _run_from_template(tmp_path, roster, out, template=template)

    rendered = out.read_text(encoding="utf-8")
    assert result.returncode == 0, result.stdout.decode("utf-8")
    assert "ORDEN NO VALIDADA: falta --flight-dir" in rendered
    assert not any(
        "flight_stall_check.py --ops-dir " in line
        and not line.lstrip().startswith("ORDEN NO VALIDADA:")
        for line in rendered.splitlines()
    )


def test_tick_order_self_check_missing_flight_dir_is_marked(
    tmp_path: Path,
) -> None:
    """WOT-2026-399a: the real self-check order carries ``--flight-dir``."""

    roster = _from_template_roster(tmp_path)
    out = tmp_path / "latido.md"

    result = _run_from_template(tmp_path, roster, out)

    rendered = out.read_text(encoding="utf-8")
    assert result.returncode == 0, result.stdout.decode("utf-8")
    assert "ORDEN NO VALIDADA: falta --flight-dir" not in rendered
    tick_block = rendered.split("<!-- LATIDO_TICK_BLOCK_VERSION: 2 -->", 1)[1].split(
        "<!-- END LATIDO_TICK_BLOCK_VERSION: 2 -->", 1
    )[0]
    assert not any(
        "flight_stall_check.py --self-check" in line and "--flight-dir" not in line
        for line in tick_block.splitlines()
    )
    assert any(
        "flight_stall_check.py --self-check --flight-dir " in line
        for line in tick_block.splitlines()
    )


def test_real_flight_start_date_does_not_reject_current_heartbeat_path(
    tmp_path: Path,
) -> None:
    """WOT-2026-399a P38: flight start date is not the heartbeat date."""

    roster = _from_template_roster(tmp_path)
    out = tmp_path / "latido.md"

    args = _from_template_args(tmp_path, roster, out)
    args[args.index("--flight-dir") + 1] = str(tmp_path / "flight" / "vuelo-20261026b")
    args[args.index("--latido-coordinadora") + 1] = str(
        tmp_path / "LATIDO_CO-343_v1_20261216.md"
    )
    command = [sys.executable, str(ROOT / "scripts/flight/render_latido.py"), *args]
    result = subprocess.run(command, capture_output=True, check=False)

    rendered = out.read_text(encoding="utf-8")
    assert result.returncode == 0, result.stdout.decode("utf-8")
    assert "ORDEN NO VALIDADA" not in rendered


def _quota_orders(rendered: str, role: str) -> list[str]:
    """Return the step-7 quota order and the requested role's tick order.

    Before: ``rendered`` is a complete generated heartbeat for ``role``.
    During: extract the backtick command and the quota line from that role block.
    After: return exactly two stripped quota orders in document order.
    """
    step7 = next(
        line for line in rendered.splitlines() if line.startswith("7. Mide cupo")
    )
    orders = [re.search(r"`([^`]*quota_tick\.py[^`]*)`", step7).group(1)]
    markers = {
        "coordinadora": (
            "<!-- LATIDO_TICK_BLOCK_VERSION: 2 -->",
            "<!-- END LATIDO_TICK_BLOCK_VERSION: 2 -->",
        ),
        "supervisora": (
            "<!-- LATIDO_TICK_BLOCK_SUPERVISORA_VERSION: 1 -->",
            "<!-- END LATIDO_TICK_BLOCK_SUPERVISORA_VERSION: 1 -->",
        ),
    }
    marker, end = markers[role]
    block = rendered.split(marker, 1)[1].split(end, 1)[0]
    orders.extend(
        line.strip() for line in re.findall(r"(?m)^.*quota_tick\.py.*$", block)
    )
    return orders


@pytest.mark.parametrize(
    ("script", "selector", "required_flag"),
    [
        ("flight_stall_check.py", "--self-check", "--flight-dir"),
        ("check_latido_alert_wiring.py", "--alert", "--roster-path"),
        ("check_latido_alert_wiring.py", "--alert", "--ops-dir"),
        ("ctx_tick.py", "", "--thread-id"),
    ],
)
def test_k222_required_flags_match_literal_rendered_template_orders(
    tmp_path: Path,
    script: str,
    selector: str,
    required_flag: str,
) -> None:
    """WOT-2026-399a: K-222 items 1-3 stay aligned with the real template."""

    roster = _from_template_roster(tmp_path)
    out = tmp_path / "latido.md"
    result = _run_from_template(tmp_path, roster, out)

    rendered = out.read_text(encoding="utf-8")
    assert result.returncode == 0, result.stdout.decode("utf-8")
    tick_block = rendered.split("<!-- LATIDO_TICK_BLOCK_VERSION: 2 -->", 1)[1].split(
        "<!-- END LATIDO_TICK_BLOCK_VERSION: 2 -->", 1
    )[0]
    orders = [
        line.strip()
        for line in tick_block.splitlines()
        if script in line and selector in line
    ]
    assert required_flag in render_latido_module._TICK_ORDER_REQUIRED_FLAGS[script]
    assert orders
    assert all(required_flag in line for line in orders)
    assert "ORDEN NO VALIDADA" not in rendered


@pytest.mark.parametrize("role", ["coordinadora", "supervisora"])
def test_399d_cupo_precede_al_detector(tmp_path: Path, role: str) -> None:
    """Before: a rendered heartbeat contains both quota and stall orders.
    During: compare their order inside the versioned tick block.
    After: the quota order precedes the first stall detector order.
    """
    roster = _from_template_roster(tmp_path)
    out = tmp_path / f"{role}.md"
    result = _run_from_template(
        tmp_path,
        roster,
        out,
        role=role,
        comando_cupo_opcional=_complete_quota_command(tmp_path),
    )
    assert result.returncode == 0, result.stdout.decode("utf-8")
    rendered = out.read_text(encoding="utf-8")
    markers = {
        "coordinadora": (
            "<!-- LATIDO_TICK_BLOCK_VERSION: 2 -->",
            "<!-- END LATIDO_TICK_BLOCK_VERSION: 2 -->",
        ),
        "supervisora": (
            "<!-- LATIDO_TICK_BLOCK_SUPERVISORA_VERSION: 1 -->",
            "<!-- END LATIDO_TICK_BLOCK_SUPERVISORA_VERSION: 1 -->",
        ),
    }
    marker, end = markers[role]
    block = rendered.split(marker, 1)[1].split(end, 1)[0]
    quota = [line for line in block.splitlines() if "quota_tick.py" in line]
    stall = [line for line in block.splitlines() if "flight_stall_check.py" in line]
    assert len(quota) == 1
    if role == "coordinadora":
        assert len(stall) >= 1
        assert block.splitlines().index(quota[0]) < block.splitlines().index(stall[0])
    else:
        assert stall == []
        assert "<!-- LATIDO_TICK_BLOCK_VERSION: 2 -->" not in rendered


@pytest.mark.parametrize("role", ["coordinadora", "supervisora"])
def test_399d_cupo_escribe_donde_lee_el_detector(tmp_path: Path, role: str) -> None:
    """Before: step 7 and the requested tick block contain the quota order.
    During: tokenize each order and inspect its final redirection.
    After: both orders write the detector's quota file.
    """
    roster = _from_template_roster(tmp_path)
    out = tmp_path / f"{role}.md"
    result = _run_from_template(
        tmp_path,
        roster,
        out,
        role=role,
        comando_cupo_opcional=_complete_quota_command(tmp_path),
    )
    assert result.returncode == 0, result.stdout.decode("utf-8")
    rendered = out.read_text(encoding="utf-8")
    orders = _quota_orders(rendered, role)
    assert len(orders) == 2
    assert len(set(orders)) == 1, repr(orders)
    for order in orders:
        tokens = tokenize(order)
        assert [value for kind, value in tokens if kind == "op"] == [">"]
        assert (
            Path([value for kind, value in tokens if kind == "word"][-1])
            == tmp_path / "ops" / QUOTA_NAME
        )


def test_399d_valor_de_cupo_idempotente_y_opcional(tmp_path: Path) -> None:
    """Before: optional quota command values cover plain and quoted paths.
    During: compose each value and compose the result a second time.
    After: valid values are unchanged on the second composition.
    """
    compose = render_latido_module._compose_quota_command
    base = "py quota_tick.py --flight-dir F"
    value, problems = compose(base, "C:/x/ops")
    assert (value, problems) == (
        "py quota_tick.py --flight-dir F > C:/x/ops/quota_last.txt",
        [],
    )
    assert compose(value, "C:/x/ops") == (value, [])
    for raw in ("py quota_tick.py --probe <PROBE>", "py QUOTA_TICK.PY --flight-dir F"):
        assert compose(raw, "C:/x/ops")[1] == []
        assert " > C:/x/ops/quota_last.txt" in compose(raw, "C:/x/ops")[0]
    assert compose("", "C:/x/ops") == ("", [])
    assert compose(None, "C:/x/ops") == (None, [])
    assert compose("NO MEDIDO", "C:/x/ops") == ("NO MEDIDO", [])
    assert compose("py otro.py > x", "C:/x/ops") == ("py otro.py > x", [])
    spaced, problems = compose(base, "C:/a b/ops")
    assert problems == []
    assert spaced.endswith(' > "C:/a b/ops/quota_last.txt"')
    assert compose(spaced, "C:/a b/ops") == (spaced, [])
    quoted, problems = compose(base, "C:/d'x/ops")
    assert quoted.endswith(' > "C:/d\'x/ops/quota_last.txt"')
    assert problems == []
    assert compose(quoted, "C:/d'x/ops") == (quoted, [])


@pytest.mark.parametrize(
    "suffix",
    [
        " > {ops}/otro.txt",
        " >> {ops}/quota_last.txt",
        " 2> {ops}/quota_last.txt",
        " | more",
        " && echo x",
        " ; echo x",
        " > {ops}/quota_last.txt extra",
        " > {ops}/quota_last.txt > {ops}/quota_last.txt",
        "\necho x",
        ' "sin cerrar',
    ],
)
def test_399d_redireccion_ajena_falla_cerrado(tmp_path: Path, suffix: str) -> None:
    """Before: a quota command has a non-canonical shell suffix.
    During: render it through the production CLI.
    After: rc 2 reports differences and does not write the output file.
    """
    roster = _from_template_roster(tmp_path)
    out = tmp_path / "latido.md"
    ops = tmp_path / "ops"
    value = _complete_quota_command(tmp_path) + suffix.format(ops=ops)
    result = _run_from_template(tmp_path, roster, out, comando_cupo_opcional=value)
    output = result.stdout.decode("utf-8")
    assert result.returncode == 2
    assert "DIFERENCIAS:" in output
    assert "--comando-cupo-opcional: " in output
    assert "quota_last.txt" in output
    assert not out.exists()


def test_399d_check_sin_ops_dir_se_marca(tmp_path: Path) -> None:
    """Before: a temporary template omits the check's ops-dir marker.
    During: render the template with otherwise complete values.
    After: the rendered check order is marked as not validated.
    """
    template = tmp_path / "template.md"
    text = LATIDO_TEMPLATE.read_text(encoding="utf-8")
    old = "check_latido_alert_wiring.py --alert --ops-dir {{OPS_DIR}}"
    assert old in text
    template.write_text(
        text.replace(old, "check_latido_alert_wiring.py --alert", 1), encoding="utf-8"
    )
    roster = _from_template_roster(tmp_path)
    out = tmp_path / "latido.md"
    result = _run_from_template(
        tmp_path,
        roster,
        out,
        template=template,
        comando_cupo_opcional=_complete_quota_command(tmp_path),
    )
    assert result.returncode == 0
    assert any(
        "check_latido_alert_wiring.py" in line
        and "ORDEN NO VALIDADA: falta --ops-dir" in line
        for line in out.read_text(encoding="utf-8").splitlines()
    )


@pytest.mark.parametrize(
    "role", ["coordinadora", "supervisora"], ids=["coordinadora", "supervisora"]
)
def test_399d_avisos_orden_de_cupo(tmp_path: Path, role: str) -> None:
    """Before: the template and operational notice use literal marker values.
    During: render and extract the two quota orders and the notice legend.
    After: rendered orders match both documented quota orders and marker names.
    """
    roster = _from_template_roster(tmp_path)
    out = tmp_path / "latido.md"
    value = "<PY> <MOTOR>/scripts/flight/quota_tick.py --flight-dir <VUELO> --monitor <MONITOR> --probe <PROBE> --codex-home <CODEX_HOME>"
    args = _from_template_args(
        tmp_path, roster, out, role=role, comando_cupo_opcional=value
    )
    for marker, replacement in (
        ("--motor-root", "<MOTOR>"),
        ("--flight-dir", "<VUELO>"),
        ("--python", "<PY>"),
        ("--backlog", "<BACKLOG>"),
        ("--latido-coordinadora", "<LATIDO_COORDINADORA>"),
        ("--latido-supervisora", "<LATIDO_SUPERVISORA>"),
    ):
        args[args.index(marker) + 1] = replacement
    args[args.index("--ops-dir") + 1] = "<OPS>"
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts/flight/render_latido.py"), *args],
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout.decode("utf-8")
    rendered = _quota_orders(out.read_text(encoding="utf-8"), role)
    notices = [
        line
        for line in (ROOT / ".agent/rules/common/avisos_parada_vuelo.md")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.startswith("<PY> ") and "quota_tick.py" in line
    ]
    assert len(notices) == 2
    assert len(set(notices)) == 1
    assert rendered == [notices[0], notices[0]], repr((rendered, notices))
    legend = (
        (ROOT / ".agent/rules/common/avisos_parada_vuelo.md")
        .read_text(encoding="utf-8")
        .split("## 6.", 1)[1]
        .split("Coordinadora:", 1)[0]
    )
    assert all(f"`<{name}>`" in legend for name in ("MONITOR", "PROBE", "CODEX_HOME"))


def test_from_template_d02_missing_marker_value_is_fail_closed(
    tmp_path: Path,
) -> None:
    """D2: an undeclared explicit marker value prevents writing --out."""

    roster = _from_template_roster(tmp_path)
    out = tmp_path / "missing-marker.md"
    args = _from_template_args(tmp_path, roster, out)
    marker_flag = "--comando-cupo-opcional"
    marker_index = args.index(marker_flag)
    del args[marker_index : marker_index + 2]
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts/flight/render_latido.py"), *args],
        capture_output=True,
        check=False,
    )

    assert result.returncode == 2
    assert "DIFERENCIAS:" in result.stdout.decode("utf-8")
    assert not out.exists()


def test_from_template_d02_template_sha12_mismatch_is_fail_closed(
    tmp_path: Path,
) -> None:
    """D2: a mismatching template digest prevents writing --out."""

    roster = _from_template_roster(tmp_path)
    out = tmp_path / "wrong-template-sha.md"
    args = _from_template_args(tmp_path, roster, out)
    args.extend(["--template-sha12", "0" * 12])
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts/flight/render_latido.py"), *args],
        capture_output=True,
        check=False,
    )

    assert result.returncode == 2
    assert "DIFERENCIAS:" in result.stdout.decode("utf-8")
    assert not out.exists()


def test_from_template_d02_unreadable_roster_is_fail_closed(tmp_path: Path) -> None:
    """D2: unreadable JSON is reported without creating --out."""

    roster = tmp_path / "unreadable-roster.json"
    roster.write_text("{not-json", encoding="utf-8")
    out = tmp_path / "unreadable-roster.md"

    result = _run_from_template(tmp_path, roster, out)

    assert result.returncode == 2
    assert "DIFERENCIAS:" in result.stdout.decode("utf-8")
    assert not out.exists()


def test_from_template_d02_both_coordinator_keys_are_fail_closed(
    tmp_path: Path,
) -> None:
    """D2: both coordinator roster keys are ambiguous and cannot render."""

    roster = json.loads(_from_template_roster(tmp_path).read_text(encoding="utf-8"))
    roster["active_roles"]["coordinadora"] = dict(roster["active_roles"]["orquestador"])
    roster_path = tmp_path / "both-coordinator-keys.json"
    roster_path.write_text(json.dumps(roster), encoding="utf-8")
    out = tmp_path / "both-coordinator-keys.md"

    result = _run_from_template(tmp_path, roster_path, out)

    assert result.returncode == 2
    assert "DIFERENCIAS:" in result.stdout.decode("utf-8")
    assert not out.exists()


def test_from_template_d02_rejects_predecessor_without_writing_out(
    tmp_path: Path,
) -> None:
    """D2: the new mode is exclusive with the historical predecessor mode."""

    roster = _from_template_roster(tmp_path)
    out = tmp_path / "exclusive-mode.md"
    args = _from_template_args(tmp_path, roster, out)
    args.extend(["--predecessor", str(PREDECESSOR)])
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts/flight/render_latido.py"), *args],
        capture_output=True,
        check=False,
    )

    assert result.returncode == 2
    assert "DIFERENCIAS:" in result.stdout.decode("utf-8")
    assert not out.exists()


@pytest.mark.skipif(os.name != "nt", reason="wiring-powershell-solo-windows")
def test_from_template_d03_wiring_gate_and_tr194_negative_control(
    tmp_path: Path,
) -> None:
    """D3: both generated roles pass wiring; the R5 mutant pair fails hermetically.

    Before: the canonical template and a production-shaped roster are available.
    During: generate both roles canonically and run the real gate, then render
    the same pair again with a bare (non-absolute) ``--powershell`` value --
    mutant R5 declared in FICHA_WOT-2026-232c.md s.7 -- and run the same gate on
    that mutated pair.
    After: the canonical pair returns rc 0 while the mutated pair returns rc 1,
    entirely in ``tmp_path`` via the renderer under test, with no external
    fixture or sibling-worktree dependency (enmienda TR-247, 2026-12-02).
    """

    roster = _from_template_roster(tmp_path)
    (tmp_path / "ops").mkdir()
    coordinator = tmp_path / "latido-coordinadora.md"
    supervisor = tmp_path / "latido-supervisora.md"
    for role, output in (
        ("coordinadora", coordinator),
        ("supervisora", supervisor),
    ):
        result = _run_from_template(
            tmp_path,
            roster,
            output,
            role=role,
            comando_cupo_opcional=_complete_quota_command(tmp_path),
        )
        assert result.returncode == 0, result.stdout.decode("utf-8")

    gate = _run_wiring_gate(roster, coordinator, supervisor)
    gate_output = gate.stdout.decode("utf-8") + gate.stderr.decode("utf-8")
    assert gate.returncode == 0, gate_output

    mutated_coordinator = tmp_path / "mutated-coordinadora.md"
    mutated_supervisor = tmp_path / "mutated-supervisora.md"
    for role, output in (
        ("coordinadora", mutated_coordinator),
        ("supervisora", mutated_supervisor),
    ):
        result = _run_from_template(
            tmp_path,
            roster,
            output,
            role=role,
            powershell="powershell",
            comando_cupo_opcional=_complete_quota_command(tmp_path),
        )
        assert result.returncode == 0, result.stdout.decode("utf-8")

    negative = _run_wiring_gate(roster, mutated_coordinator, mutated_supervisor)
    negative_output = negative.stdout.decode("utf-8") + negative.stderr.decode("utf-8")
    assert negative.returncode == 1, negative_output


def _real_roster() -> dict:
    return {
        "schema_version": 1,
        "flight_id": "vuelo-test",
        "updated_at": "2026-11-08T08:44:56+01:00",
        "updated_by": "CO-9",
        "rules": {},
        "session_types": {},
        "sessions": {},
        "capacity": {},
        "excluded_lenses": {},
        "quota": {},
        "quarantine": {},
        "roster_fixes": [],
        "active_roles": {
            "_schema_note": "known metadata",
            "orquestador": {
                "threadId": "mcp:00000000-0000-4000-8000-000000000017",
                "session_code": "CO-56",
                "since": "2026-11-08T08:44:56+01:00",
                "set_by": "CO-54",
                "predecessor_threadId": "mcp:00000000-0000-4000-8000-000000000002",
                "version": 147,
                "status": "active",
                "approved_by": "CO-54",
                "nota": "known",
                "estado": "ACTIVO",
            },
            "supervisor": {
                "threadId": "mcp:00000000-0000-4000-8000-000000000002",
                "session_code": "CO-55",
                "since": "2026-11-08T08:44:56+01:00",
                "set_by": "CO-54",
                "predecessor_threadId": "mcp:00000000-0000-4000-8000-000000000032",
                "version": 48,
                "status": "active",
            },
        },
        "cadena_contexto": [
            {
                "threadId": "mcp:00000000-0000-4000-8000-000000000032",
                "session_code": "CO-54",
                "hasta": "2026-11-08T08:44:56+01:00",
                "cerrado_por": "CO-54",
            },
            {"threadId": "mcp:old", "session_code": "CO-53"},
        ],
    }


def test_reduce_real_roster_to_consumed_shape() -> None:
    reduced, errors = reduce_roster(_real_roster())

    assert errors == []
    assert reduced == json.loads(ROSTER.read_text(encoding="utf-8"))


def test_reduce_real_roster_rejects_unknown_field() -> None:
    real = _real_roster()
    real["active_roles"]["supervisor"]["new_field"] = "must fail"

    reduced, errors = reduce_roster(real)

    assert reduced is None
    assert (
        "campo de roster no consumido: new_field en active_roles.supervisor" in errors
    )


def test_error_reduce_roster_active_roles_no_dict() -> None:
    reduced, errors = reduce_roster({"active_roles": None, "cadena_contexto": []})

    assert reduced is None
    assert any("active_roles debe ser dict" in error for error in errors)


def test_error_reduce_roster_objeto_ausente() -> None:
    reduced, errors = reduce_roster(
        {"active_roles": {"orquestador": None}, "cadena_contexto": [{}]}
    )

    assert reduced is None
    assert any(
        "objeto ausente en active_roles.orquestador" in error for error in errors
    )


def test_error_reduce_roster_cadena_vacia() -> None:
    reduced, errors = reduce_roster({"active_roles": {}, "cadena_contexto": []})

    assert reduced is None
    assert any(
        "cadena_contexto debe tener al menos un elemento" in error for error in errors
    )


def test_error_reduce_roster_contexto_no_dict() -> None:
    reduced, errors = reduce_roster({"active_roles": {}, "cadena_contexto": ["x"]})

    assert reduced is None
    assert any("objeto ausente en cadena_contexto[0]" in error for error in errors)


def test_fixtures_sin_identificadores_reales() -> None:
    texts = [
        path.read_text(encoding="utf-8") for path in (PREDECESSOR, SUCCESSOR, ROSTER)
    ]
    combined = "".join(texts)
    uuids = re.findall(
        r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}",
        combined,
    )

    assert all(uuid.startswith("00000000-0000-4000-8000-") for uuid in uuids)
    assert re.findall(r"[0-9a-fA-F]{32}", combined) == []
    assert len(uuids) >= 60


def test_reduce_roster_tolera_ancestro_directo() -> None:
    real = _real_roster()
    real["active_roles"]["ancestro_directo"] = {
        "threadId": "mcp:00000000-0000-4000-8000-000000000001",
        "session_code": "CO-99",
    }

    reduced, errors = reduce_roster(real)

    assert errors == []
    assert reduced is not None
    assert set(reduced["active_roles"]) == {"orquestador", "supervisor"}


def test_reduce_roster_acepta_ctx_umbrales() -> None:
    """WOT-2026-226e: el renderer no rechaza la configuracion viva de contexto."""
    real = _real_roster()
    real["ctx_umbrales"] = {"prepare_at": 400000}

    reduced, errors = reduce_roster(real)

    assert errors == []
    assert reduced is not None


def _template_contract_region(text: str, start_anchor: str, end_anchor: str) -> str:
    """Extract one live template contract section for P29 assertions.

    Before: ``text`` is one of the real repository templates.
    During: locate the named section boundaries without synthesizing a fixture.
    After: return only the section whose citations are being audited.
    """
    start = text.index(start_anchor)
    end = text.index(end_anchor, start)
    return text[start:end]


def _mutate_template_region(
    text: str, start_anchor: str, end_anchor: str, old: str, new: str
) -> str:
    """Apply one guarded mutation inside a real template section."""
    start = text.index(start_anchor)
    end = text.index(end_anchor, start)
    region = text[start:end]
    assert region.count(old) == 1, f"fixture fragment is not unique: {old!r}"
    return text[:start] + region.replace(old, new, 1) + text[end:]


def _assert_dynamic_manifest_contract(arranque: str, handoff: str) -> None:
    """Assert the P29 dynamic-mode and manifest contract for both templates."""
    sections = (
        _template_contract_region(arranque, "5b.", "\n6."),
        _template_contract_region(handoff, "\n1.", "\n2."),
    )
    route = "{{FLIGHT_DIR}}/diseno/MANIFIESTO_ARRANQUE_ROLES_<fecha>.md"
    for section in sections:
        assert "stop_consult_mode.py status" in section
        assert "{{CONSULT_MODE}}" in section
        assert "{{MANIFEST_PATH}}" in section
        assert "{{MANIFEST_SHA256}}" in section
        assert route in section
        assert "recomputa" in section
        assert not re.search(r"\b[A-Za-z]:[\\/]", section)
        assert not re.search(r"(?<![A-Za-z0-9])[0-9a-f]{64}(?![A-Za-z0-9])", section)


def test_p29_real_templates_cite_live_mode_and_manifest_contract() -> None:
    """P29 positive: audit the real ARRANQUE and HANDOFF template sections."""
    arranque = (
        ROOT / "prompts/vuelo_pilares_templates/ARRANQUE_PLANTILLA.md"
    ).read_text(encoding="utf-8")
    handoff = (ROOT / "prompts/vuelo_pilares_templates/HANDOFF_PLANTILLA.md").read_text(
        encoding="utf-8"
    )

    _assert_dynamic_manifest_contract(arranque, handoff)


@pytest.mark.parametrize(
    ("target", "old"),
    [
        ("arranque", "{{CONSULT_MODE}}"),
        ("handoff", "{{CONSULT_MODE}}"),
        ("arranque", "{{MANIFEST_PATH}}"),
        ("handoff", "{{MANIFEST_SHA256}}"),
    ],
)
def test_p29_removing_one_real_template_citation_is_rejected(
    target: str, old: str
) -> None:
    """P29 negative: removing any required citation fails the same validator."""
    arranque = (
        ROOT / "prompts/vuelo_pilares_templates/ARRANQUE_PLANTILLA.md"
    ).read_text(encoding="utf-8")
    handoff = (ROOT / "prompts/vuelo_pilares_templates/HANDOFF_PLANTILLA.md").read_text(
        encoding="utf-8"
    )
    if target == "arranque":
        arranque = _mutate_template_region(arranque, "5b.", "\n6.", old, "")
    else:
        handoff = _mutate_template_region(handoff, "\n1.", "\n2.", old, "")

    with pytest.raises(AssertionError):
        _assert_dynamic_manifest_contract(arranque, handoff)


def test_legacy_legacy_index_flag_is_rejected() -> None:
    """Reject the legacy flag through the sole permitted negative control.

    This is the only negative control allowed to invoke the legacy index flag,
    as required by r-01 and r-04 of the ficha matrix, and the only literal
    occurrence of that flag in this test file.
    """
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/flight/render_latido.py"),
            "--predecessor",
            str(PREDECESSOR),
            "--roster",
            str(ROSTER),
            "--go-index",
            "2",
        ],
        capture_output=True,
        check=False,
    )

    assert result.returncode != 0
    assert "unrecognized arguments" in result.stderr.decode("utf-8")


@pytest.mark.parametrize(
    ("target", "old", "new"),
    [
        ("arranque", "{{CONSULT_MODE}}", "on --mode activo"),
        ("handoff", "{{MANIFEST_SHA256}}", "a" * 64),
        (
            "arranque",
            "{{FLIGHT_DIR}}/diseno/MANIFIESTO_ARRANQUE_ROLES_<fecha>.md",
            "C:/flight/diseno/MANIFIESTO_ARRANQUE_ROLES_<fecha>.md",
        ),
    ],
)
def test_p29_hardcoded_mode_hash_and_absolute_route_are_rejected(
    target: str, old: str, new: str
) -> None:
    """P29 mutants: fixed mode, literal hash, and absolute route are rejected."""
    arranque = (
        ROOT / "prompts/vuelo_pilares_templates/ARRANQUE_PLANTILLA.md"
    ).read_text(encoding="utf-8")
    handoff = (ROOT / "prompts/vuelo_pilares_templates/HANDOFF_PLANTILLA.md").read_text(
        encoding="utf-8"
    )
    if target == "arranque":
        arranque = _mutate_template_region(arranque, "5b.", "\n6.", old, new)
    else:
        handoff = _mutate_template_region(handoff, "\n1.", "\n2.", old, new)

    with pytest.raises(AssertionError):
        _assert_dynamic_manifest_contract(arranque, handoff)


@pytest.mark.parametrize("role", ["coordinadora", "supervisora"])
def test_m4_01_latido_lleva_fuente(tmp_path: Path, role: str) -> None:
    """LATIDO carries template and roster byte hashes in its source line."""
    roster = _from_template_roster(tmp_path)
    out = tmp_path / f"latido-{role}.md"
    result = _run_from_template(tmp_path, roster, out, role=role)
    line = out.read_text(encoding="utf-8").splitlines()[1]
    assert result.returncode == 0
    assert "; Fuente: plantilla=" in line
    assert hashlib.sha256(LATIDO_TEMPLATE.read_bytes()).hexdigest()[:12] in line
    assert hashlib.sha256(roster.read_bytes()).hexdigest()[:12] in line


def test_m4_01_handoff_es_la_plantilla_sustituida_y_sin_fuente(tmp_path: Path) -> None:
    """HANDOFF renders its template contract without a LATIDO source line."""
    flight = tmp_path / "flight" / "vuelo-fixture"
    manifest = _materialize_handoff_manifest(flight)
    out = tmp_path / "HANDOFF.md"
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/flight/render_latido.py"),
            "--handoff",
            "--fl-dir",
            str(flight),
            "--in-code",
            "CO-11",
            "--motor-root",
            str(ROOT),
            "--out",
            str(out),
        ],
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0
    source = (ROOT / "prompts/vuelo_pilares_templates/HANDOFF_PLANTILLA.md").read_text(
        encoding="utf-8"
    )
    dynamic, errors = render_latido_module._resolve_handoff_dynamic_markers(
        flight, sys.executable
    )
    assert errors == []
    values = {
        "VUELO_ID": flight.resolve().name,
        "RECEPTOR": "CO-11",
        "FLIGHT_DIR": str(flight.resolve()).replace("\\", "/"),
        "PYTHON": str(Path(sys.executable).resolve()).replace("\\", "/"),
        "MOTOR_ROOT": str(ROOT.resolve()).replace("\\", "/"),
        **dynamic,
    }
    expected = source
    for marker, value in values.items():
        expected = expected.replace("{{" + marker + "}}", value)
    assert out.read_bytes() == expected.encode("utf-8")
    assert manifest.read_bytes() and "Fuente:" not in expected


def test_m4_02_no_queda_derivacion() -> None:
    """The predecessor derivation entry points are absent from source."""
    source = (ROOT / "scripts/flight/render_latido.py").read_text(encoding="utf-8")
    assert "_derive_predecessor" not in source
    assert "_ensure_tick_block" not in source
    assert "def render_latido(" not in source


@pytest.mark.parametrize("option", ["--predecessor", "--juicio"])
@pytest.mark.parametrize("mode", ["template", "handoff"])
@pytest.mark.parametrize("with_value", [False, True])
def test_m4_02_opciones_retiradas_se_rechazan(
    tmp_path: Path, option: str, mode: str, with_value: bool
) -> None:
    """Retired options fail after a complete positive invocation."""
    out = tmp_path / "out.md"
    if mode == "template":
        roster = _from_template_roster(tmp_path)
        valid = _from_template_args(tmp_path, roster, out)
    else:
        flight = tmp_path / "flight" / "vuelo-fixture"
        _materialize_handoff_manifest(flight)
        valid = [
            "--handoff",
            "--fl-dir",
            str(flight),
            "--in-code",
            "CO-11",
            "--motor-root",
            str(ROOT),
            "--out",
            str(out),
        ]
    positive = _main(valid)
    assert positive == 0 and out.exists()
    original = out.read_bytes()
    args = [option] + (["x"] if with_value else []) + valid
    if mode == "template":
        args += ["--from-template"]
    elif mode == "handoff":
        args += ["--handoff"]
    stream = io.StringIO()
    with redirect_stdout(stream):
        rc = _main(args)
    assert (
        rc == 2
        and option in stream.getvalue()
        and "--from-template" in stream.getvalue()
        and "DIFERENCIAS:" in stream.getvalue()
        and out.read_bytes() == original
    )


@pytest.mark.parametrize("option", ["--predecessor", "--juicio"])
@pytest.mark.parametrize("with_value", [False, True])
def test_m4_02_opciones_retiradas_solas(
    tmp_path: Path, option: str, with_value: bool
) -> None:
    """Retired options alone fail without selecting a rendering mode."""
    out = tmp_path / "out.md"
    out.write_bytes(b"sentinel")
    args = [option] + (["x"] if with_value else []) + ["--out", str(out)]
    stream = io.StringIO()
    with redirect_stdout(stream):
        rc = _main(args)
    assert (
        rc == 2
        and option in stream.getvalue()
        and "--from-template" in stream.getvalue()
        and out.read_bytes() == b"sentinel"
    )


def test_m4_02_sin_modo_da_rc2(tmp_path: Path) -> None:
    """The CLI reports the missing rendering mode."""
    stream = io.StringIO()
    with redirect_stdout(stream):
        rc = _main(
            [
                "--roster",
                str(tmp_path / "roster.json"),
                "--out",
                str(tmp_path / "out.md"),
            ]
        )
    assert (
        rc == 2
        and "DIFERENCIAS:" in stream.getvalue()
        and not (tmp_path / "out.md").exists()
    )


def test_m4_06_salida_no_escribible(tmp_path: Path) -> None:
    """LATIDO and HANDOFF reject an output path in a missing directory."""
    roster = _from_template_roster(tmp_path)
    good = tmp_path / "good.md"
    valid = _from_template_args(tmp_path, roster, good)
    assert _main(valid) == 0
    flight = tmp_path / "flight" / "vuelo-fixture"
    _materialize_handoff_manifest(flight)
    handoff_dir = tmp_path / "handoff"
    handoff_dir.mkdir()
    handoff_good = handoff_dir / "out.md"
    handoff_args = [
        "--handoff",
        "--fl-dir",
        str(flight),
        "--in-code",
        "CO-11",
        "--motor-root",
        str(ROOT),
        "--out",
        str(handoff_good),
    ]
    control = subprocess.run(
        [sys.executable, str(ROOT / "scripts/flight/render_latido.py"), *handoff_args],
        capture_output=True,
        check=False,
    )
    assert control.returncode == 0 and handoff_good.exists()

    bad = tmp_path / "missing" / "out.md"
    invalid = _from_template_args(tmp_path, roster, bad)
    stream = io.StringIO()
    with redirect_stdout(stream):
        rc = _main(invalid)
    assert rc == 2 and "no se pudo escribir --out" in stream.getvalue()
    assert not bad.exists()

    handoff = tmp_path / "missing-handoff" / "out.md"
    handoff_args[-1] = str(handoff)
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts/flight/render_latido.py"), *handoff_args],
        capture_output=True,
        check=False,
    )
    assert result.returncode == 2
    assert "no se pudo escribir --out" in result.stdout.decode("utf-8")
    assert not handoff.exists()


def test_m4_06_salida_por_stdout(tmp_path: Path) -> None:
    """Template output to stdout is byte-identical and UTF-8 normalized."""
    roster = _from_template_roster(tmp_path)
    out = tmp_path / "out.md"
    with_output = _from_template_args(tmp_path, roster, out)
    written = subprocess.run(
        [sys.executable, str(ROOT / "scripts/flight/render_latido.py"), *with_output],
        capture_output=True,
        check=False,
    )
    assert written.returncode == 0
    without_output = list(with_output)
    index = without_output.index("--out")
    del without_output[index : index + 2]
    streamed = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/flight/render_latido.py"),
            *without_output,
        ],
        capture_output=True,
        check=False,
    )
    assert streamed.returncode == 0
    assert streamed.stdout == out.read_bytes()
    assert b"\r\n" not in streamed.stdout
    assert any(byte >= 128 for byte in streamed.stdout)


@pytest.mark.parametrize(
    "mutation", ["root_list", "active_roles", "missing", "null", "list"]
)
def test_m4_03_roster_con_mala_forma(tmp_path: Path, mutation: str) -> None:
    """Malformed roster shapes fail closed without a traceback or overwrite."""
    roster = _from_template_roster(tmp_path)
    out = tmp_path / "out.md"
    base = _from_template_args(tmp_path, roster, out)
    assert _main(base) == 0
    original = out.read_bytes()
    value = json.loads(roster.read_text(encoding="utf-8"))
    if mutation == "root_list":
        value = []
        cause = "la raiz debe ser un objeto JSON"
    elif mutation == "active_roles":
        value["active_roles"] = []
        cause = "active_roles debe ser un objeto"
    elif mutation == "missing":
        del value["active_roles"]["orquestador"]["threadId"]
        cause = "threadId"
    elif mutation == "null":
        value["active_roles"]["orquestador"]["threadId"] = None
        cause = "threadId"
    else:
        value["active_roles"]["orquestador"]["threadId"] = []
        cause = "threadId"
    roster.write_text(json.dumps(value), encoding="utf-8", newline="\n")
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts/flight/render_latido.py"), *base],
        capture_output=True,
        check=False,
    )
    stdout = result.stdout.decode("utf-8")
    assert result.returncode == 2
    assert cause in stdout and "Traceback" not in stdout
    assert out.read_bytes() == original


def test_m4_02_no_salen_en_la_ayuda() -> None:
    """Argparse help omits retired options."""
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts/flight/render_latido.py"), "--help"],
        capture_output=True,
        check=False,
    )
    text = result.stdout.decode("utf-8")
    assert result.returncode == 0
    assert all(value not in text for value in ("predecessor", "juicio", "resolve-dir"))


@pytest.mark.parametrize("mode", ["latido", "handoff"])
@pytest.mark.parametrize("mutation", ["missing", "undeclared", "unvalued"])
def test_m4_03_latido_y_handoff_incompletos(
    tmp_path: Path, mode: str, mutation: str
) -> None:
    """Each incomplete invocation has a green control and preserves output."""
    out = tmp_path / "out.md"
    if mode == "latido":
        roster = _from_template_roster(tmp_path)
        base = _from_template_args(tmp_path, roster, out)
    else:
        flight = tmp_path / "flight" / "vuelo-fixture"
        _materialize_handoff_manifest(flight)
        base = [
            "--handoff",
            "--fl-dir",
            str(flight),
            "--in-code",
            "CO-11",
            "--motor-root",
            str(ROOT),
            "--out",
            str(out),
        ]
    positive = _main(base)
    assert positive == 0 and out.exists()
    original = out.read_bytes()
    args = list(base)
    if mutation == "missing":
        if mode == "latido":
            args[args.index("--template") + 1] = str(tmp_path / "missing.md")
        else:
            args += ["--template", str(tmp_path / "missing.md")]
        cause = "template"
    elif mutation == "undeclared":
        if mode == "handoff":
            args += [
                "--template",
                str(ROOT / "prompts/vuelo_pilares_templates/HANDOFF_PLANTILLA.md"),
            ]
        template_index = args.index("--template") + 1
        copied = tmp_path / f"{mode}-undeclared.md"
        copied.write_text(
            Path(args[template_index]).read_text(encoding="utf-8") + "\n{{FANTASMA}}\n",
            encoding="utf-8",
        )
        args[template_index] = str(copied)
        cause = "marcadores"
    elif mutation == "unvalued":
        if mode == "handoff":
            args += [
                "--template",
                str(ROOT / "prompts/vuelo_pilares_templates/HANDOFF_PLANTILLA.md"),
            ]
        template_index = args.index("--template") + 1
        copied = tmp_path / f"{mode}-unvalued.md"
        copied.write_text(
            Path(args[template_index])
            .read_text(encoding="utf-8")
            .replace(
                "Marcadores declarados:", "Marcadores declarados: {{FANTASMA}}", 1
            ),
            encoding="utf-8",
        )
        args[template_index] = str(copied)
        cause = "FANTASMA"
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts/flight/render_latido.py"), *args],
        capture_output=True,
        check=False,
    )
    stdout = result.stdout.decode("utf-8")
    assert result.returncode == 2 and "DIFERENCIAS:" in stdout and cause in stdout
    assert out.read_bytes() == original


def test_m4_06_un_solo_escritor() -> None:
    """Both producer modules obey the single-writer rule."""
    import scripts.flight.check_producer_registry as producer_registry

    source = (ROOT / "scripts/flight/render_latido.py").read_text(encoding="utf-8")
    generator = (ROOT / "scripts/flight/gen_brief_roles.py").read_text(encoding="utf-8")
    assert source.count("args.out.write_text") == 1
    assert producer_registry._WRITE.search("x.write_text(") is not None
    assert producer_registry._WRITE.search(generator) is None


@pytest.mark.parametrize(
    ("role", "mutation", "expected_cause"),
    [
        (role, mutation, cause)
        for role in ("coordinadora", "supervisora")
        for mutation, cause in (
            ("sin_cerrar", "marca de puesto sin cerrar"),
            ("anidada", "marca de puesto anidada"),
            ("cierre_sin_apertura", "cierre de puesto sin apertura"),
            ("cierre_de_otro", "cierre de otro puesto"),
            ("puesto_desconocido", "puesto desconocido: coordinador"),
            ("mal_escrita", "marca de puesto mal escrita"),
        )
    ],
    ids=[
        f"{role}-{mutation}"
        for role in ("coordinadora", "supervisora")
        for mutation in (
            "sin_cerrar",
            "anidada",
            "cierre_sin_apertura",
            "cierre_de_otro",
            "puesto_desconocido",
            "mal_escrita",
        )
    ],
)
def test_399e_e01_marca_mal_puesta_no_produce_documento(
    tmp_path: Path,
    role: str,
    mutation: str,
    expected_cause: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """WOT-2026-399e e-01: every malformed role mark fails closed.

    Before: the real template is available and the output path contains a sentinel.
    During: render a guarded mutation through ``_main`` and capture its diagnostic.
    After: rc 2 reports the exact line and cause while preserving the sentinel.
    """
    source = LATIDO_TEMPLATE.read_text(encoding="utf-8")
    control_template = tmp_path / "control-template.md"
    control_template.write_text(source, encoding="utf-8", newline="\n")
    control_out = tmp_path / "control.md"
    control = _main(
        _from_template_args(
            tmp_path,
            _from_template_roster(tmp_path),
            control_out,
            role=role,
            template=control_template,
        )
    )
    capsys.readouterr()
    assert control == 0
    assert control_out.exists()

    lines = source.splitlines(keepends=True)
    if mutation == "sin_cerrar":
        closing = "<!-- FIN SOLO supervisora -->"
        closing_indexes = [i for i, line in enumerate(lines) if line.strip() == closing]
        assert closing_indexes
        closing_index = closing_indexes[-1]
        opening = "<!-- SOLO supervisora -->"
        opening_index = max(
            i for i in range(closing_index) if lines[i].strip() == opening
        )
        expected_line = opening_index + 1
        del lines[closing_index]
    elif mutation == "anidada":
        opening = "<!-- SOLO coordinadora -->"
        opening_index = next(
            i for i, line in enumerate(lines) if line.strip() == opening
        )
        lines.insert(opening_index + 1, "<!-- SOLO supervisora -->\n")
        expected_line = opening_index + 2
    elif mutation == "cierre_sin_apertura":
        assert lines[1].strip() == ""
        lines[1] = "<!-- FIN SOLO coordinadora -->\n"
        expected_line = 2
    elif mutation == "cierre_de_otro":
        closing = "<!-- FIN SOLO coordinadora -->"
        closing_index = next(
            i for i, line in enumerate(lines) if line.strip() == closing
        )
        lines[closing_index] = "<!-- FIN SOLO supervisora -->\n"
        expected_line = closing_index + 1
    elif mutation == "puesto_desconocido":
        opening = "<!-- SOLO coordinadora -->"
        opening_index = next(
            i for i, line in enumerate(lines) if line.strip() == opening
        )
        lines[opening_index] = "<!-- SOLO coordinador -->\n"
        expected_line = opening_index + 1
    else:
        opening = "<!-- SOLO coordinadora -->"
        opening_index = next(
            i for i, line in enumerate(lines) if line.strip() == opening
        )
        lines[opening_index] = "<!--SOLO coordinadora-->\n"
        expected_line = opening_index + 1

    template = tmp_path / f"broken-{role}-{mutation}.md"
    template.write_text("".join(lines), encoding="utf-8", newline="\n")
    out = tmp_path / f"broken-{role}-{mutation}.md.out"
    sentinel = b"sentinel-399e"
    out.write_bytes(sentinel)
    rc = _main(
        _from_template_args(
            tmp_path, _from_template_roster(tmp_path), out, role=role, template=template
        )
    )
    output = capsys.readouterr().out
    assert rc == 2
    assert "DIFERENCIAS:" in output
    assert f"marcas de puesto: linea {expected_line}: {expected_cause}" in output
    assert out.read_bytes() == sentinel


@pytest.mark.parametrize(
    "bad_mark",
    [
        "<!-- solo coordinadora -->",
        "<!-- SOLO coordinadora --> texto",
        "texto <!-- FIN SOLO coordinadora -->",
        "<!-- SOLO -->",
        "<!-- FIN SOLO coordinadora",
        "<!--  SOLO coordinadora -->",
        "<!-- SOLOsupervisora -->",
        "<!-- SOLO_supervisora -->",
        "<!-- FINSOLO supervisora -->",
    ],
    ids=[
        "lowercase",
        "trailing-text",
        "leading-text",
        "missing-role",
        "missing-end",
        "double-space",
        "sin-espacio",
        "guion-bajo",
        "fin-pegado",
    ],
)
@pytest.mark.parametrize(
    "role", ["coordinadora", "supervisora"], ids=["coordinadora", "supervisora"]
)
def test_399e_e01_forma_no_exacta(role: str, bad_mark: str) -> None:
    """WOT-2026-399e e-01: near-miss marks are rejected identically.

    Before: a short document has two ordinary lines around one malformed mark.
    During: call the shared role cutter for each requested role.
    After: both roles raise the exact line-numbered malformed-mark error.
    """
    text = f"normal 1\n{bad_mark}\nnormal 2"
    with pytest.raises(ValueError, match=r"^linea 2: marca de puesto mal escrita$"):
        render_latido_module.latido_para_rol(text, role)


@pytest.mark.parametrize(
    "role", ["coordinadora", "supervisora"], ids=["coordinadora", "supervisora"]
)
def test_399e_e04_ni_secciones_del_otro_ni_marcas(tmp_path: Path, role: str) -> None:
    """WOT-2026-399e e-04: a rendered heartbeat excludes the other role.

    Before: the real template contains common, coordinator-only, and supervisor-only lines.
    During: classify template lines with a local marker reader and render one role.
    After: only common and own lines remain, with both role marker syntaxes removed.
    """
    source = LATIDO_TEMPLATE.read_text(encoding="utf-8")
    states: dict[str, list[str]] = {
        "comunes": [],
        "coordinadora": [],
        "supervisora": [],
    }
    current: str | None = None
    role_markers = {
        "<!-- SOLO coordinadora -->": ("open", "coordinadora"),
        "<!-- FIN SOLO coordinadora -->": ("close", "coordinadora"),
        "<!-- SOLO supervisora -->": ("open", "supervisora"),
        "<!-- FIN SOLO supervisora -->": ("close", "supervisora"),
    }
    for raw in source.splitlines():
        match = role_markers.get(raw.strip())
        if match:
            current = None if match[0] == "close" else match[1]
            continue
        states[current or "comunes"].append(raw)
    other = "supervisora" if role == "coordinadora" else "coordinadora"
    assert len(states[other]) > 0
    roster = _from_template_roster(tmp_path)
    out = tmp_path / f"{role}.md"
    assert _main(_from_template_args(tmp_path, roster, out, role=role)) == 0
    rendered = out.read_text(encoding="utf-8").splitlines()[2:]
    assert not any("SOLO coordinadora -->" in line for line in rendered)
    assert not any("SOLO supervisora -->" in line for line in rendered)
    common_or_own = states["comunes"] + states[role]
    for line in states[other]:
        assert "{{" in line or line in common_or_own or line not in rendered
    assert len(rendered) == len(states["comunes"]) + len(states[role])


@pytest.mark.parametrize(
    "role", ["coordinadora", "supervisora"], ids=["coordinadora", "supervisora"]
)
def test_399e_e04_recorte_exacto_con_crlf(role: str) -> None:
    """WOT-2026-399e e-04: role trimming preserves CRLF and final-newline shape.

    Before: a short CRLF document has one section for each role and common lines.
    During: call the cutter directly for each role.
    After: the returned bytes-equivalent text is exactly the hand-written expectation.
    """
    text = (
        "antes\r\n"
        "  <!-- SOLO coordinadora -->\r\n"
        "coord\r\n"
        "  <!-- FIN SOLO coordinadora -->\r\n"
        "entre\r\n"
        "  <!-- SOLO supervisora -->\r\n"
        "sup\r\n"
        "  <!-- FIN SOLO supervisora -->\r\n"
        "despues"
    )
    expected = {
        "coordinadora": "antes\r\ncoord\r\nentre\r\ndespues",
        "supervisora": "antes\r\nentre\r\nsup\r\ndespues",
    }
    assert render_latido_module.latido_para_rol(text, role) == expected[role]


@pytest.mark.parametrize(
    "role", ["coordinadora", "supervisora"], ids=["coordinadora", "supervisora"]
)
def test_399e_e05_sin_marcas_sale_igual(role: str) -> None:
    """WOT-2026-399e e-05: un texto sin marcas is identical for both roles.

    Before: the input mixes blank lines, an ordinary HTML comment, CRLF, and LF.
    During: call the cutter directly without normalizing the input.
    After: the exact mixed-ending input is returned unchanged.
    """
    text = "uno\r\n\r\n<!-- comentario normal -->\n\ncuatro"
    assert render_latido_module.latido_para_rol(text, role) == text


def test_399e_e09_ninguna_linea_se_pierde() -> None:
    """WOT-2026-399e e-09: every non-marker template line survives in a role.

    Before: every non-marker line of the real template receives a unique number.
    During: render both roles and collect those numbers from each output.
    After: the union is complete, common lines occur twice, and role lines once.
    """
    source_lines = LATIDO_TEMPLATE.read_text(encoding="utf-8").splitlines(keepends=True)
    role_markers = {
        "<!-- SOLO coordinadora -->": ("open", "coordinadora"),
        "<!-- FIN SOLO coordinadora -->": ("close", "coordinadora"),
        "<!-- SOLO supervisora -->": ("open", "supervisora"),
        "<!-- FIN SOLO supervisora -->": ("close", "supervisora"),
    }
    numbered: list[str] = []
    expected_common: list[int] = []
    expected_role: dict[str, list[int]] = {"coordinadora": [], "supervisora": []}
    current: str | None = None
    for number, line in enumerate(source_lines, 1):
        stripped = line.rstrip("\r\n").strip()
        marker = role_markers.get(stripped)
        if marker:
            numbered.append(line)
            current = None if marker[0] == "close" else marker[1]
            continue
        numbered.append(f"{number}|{line}")
        if current is None:
            expected_common.append(number)
        else:
            expected_role[current].append(number)
    outputs: dict[str, list[int]] = {}
    for requested in ("coordinadora", "supervisora"):
        rendered = render_latido_module.latido_para_rol("".join(numbered), requested)
        values = [int(line.split("|", 1)[0]) for line in rendered.splitlines()]
        assert values == sorted(expected_common + expected_role[requested])
        outputs[requested] = values
    expected_all = set(
        expected_common + expected_role["coordinadora"] + expected_role["supervisora"]
    )
    assert set(outputs["coordinadora"]) | set(outputs["supervisora"]) == expected_all
    assert set(outputs["coordinadora"]) & set(outputs["supervisora"]) == set(
        expected_common
    )
    assert set(outputs["coordinadora"]) - set(outputs["supervisora"]) == set(
        expected_role["coordinadora"]
    )
    assert set(outputs["supervisora"]) - set(outputs["coordinadora"]) == set(
        expected_role["supervisora"]
    )
