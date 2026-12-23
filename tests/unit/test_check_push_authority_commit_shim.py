"""Pruebas del shim de admisión commit-msg de 426a."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from scripts import check_push_authority as cpa

from tests.unit.test_check_backlog_admission import (
    _local_valid_receipt_message,
    _stage_local_admission,
    git,
    init_repo,
)


def _env() -> dict[str, str]:
    """Devuelve el entorno sin variables que interfieren con el shim."""
    return {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("GIT_", "PRE_COMMIT", "AGENT_"))
    }


def _run_shim(tmp_path: Path, checkout: Path) -> subprocess.CompletedProcess[str]:
    """Ejecuta el shim generado desde el checkout indicado."""
    shim = tmp_path / "commit-msg.legacy"
    shim.write_text(cpa.COMMIT_ADMISSION_SHIM, encoding="utf-8", newline="\n")
    return subprocess.run(
        [sys.executable, str(shim), "COMMIT_MSG"],
        cwd=checkout,
        env=_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def _fake_guard(root: Path, rc: int, mode: str = "--native-commit-msg") -> Path:
    """Crea un guard falso que registra argumentos y cwd."""
    script = root / "scripts" / "check_push_authority.py"
    script.parent.mkdir(parents=True, exist_ok=True)
    calls = script.parent / "calls.json"
    script.write_text(
        "# "
        + mode
        + "\n"
        + "import json\n"
        + "import os\n"
        + "import sys\n"
        + "with open(os.path.join(os.path.dirname(__file__), 'calls.json'), 'w', encoding='utf-8') as handle:\n"
        + "    json.dump({'args': sys.argv[1:], 'cwd': os.getcwd()}, handle)\n"
        + f"sys.exit({rc})\n",
        encoding="utf-8",
        newline="\n",
    )
    return calls


def _write_link(checkout: Path, text: str, encoding: str = "utf-8") -> None:
    """Escribe el link del motor en el checkout."""
    link = checkout / ".agent" / "config" / "motor_destination_link.json"
    link.parent.mkdir(parents=True, exist_ok=True)
    link.write_text(text, encoding=encoding, newline="\n")


@pytest.mark.parametrize(
    ("case", "setup"),
    [
        ("sin_link", lambda checkout: None),
        (
            "motor_inexistente",
            lambda checkout: _write_link(
                checkout, json.dumps({"motor_root": str(checkout / "missing")})
            ),
        ),
        (
            "motor_sin_guard",
            lambda checkout: (
                (checkout / "motor").mkdir(),
                _write_link(
                    checkout, json.dumps({"motor_root": str(checkout / "motor")})
                ),
            ),
        ),
        (
            "guard_sin_modo",
            lambda checkout: (
                _fake_guard(checkout / "motor", 0, mode="otro"),
                _write_link(
                    checkout, json.dumps({"motor_root": str(checkout / "motor")})
                ),
            ),
        ),
        ("link_no_json", lambda checkout: _write_link(checkout, "{corrupt")),
        ("sin_motor_root", lambda checkout: _write_link(checkout, "{}")),
        ("link_lista", lambda checkout: _write_link(checkout, "[]")),
        ("link_null", lambda checkout: _write_link(checkout, "null")),
        (
            "motor_root_numero",
            lambda checkout: _write_link(checkout, '{"motor_root": 7}'),
        ),
    ],
    ids=[
        "sin_link",
        "motor_inexistente",
        "motor_sin_guard",
        "guard_sin_modo",
        "link_no_json",
        "sin_motor_root",
        "link_lista",
        "link_null",
        "motor_root_numero",
    ],
)
def test_426a_sin_fichero_ni_motor_resoluble_bloquea_con_mensaje(
    tmp_path: Path, case: str, setup
) -> None:
    """Bloquea cuando el checkout no tiene guard ni motor resoluble."""
    checkout = tmp_path / case
    checkout.mkdir()
    setup(checkout)

    result = _run_shim(tmp_path, checkout)

    assert result.returncode == 2
    assert (
        "falta " + os.path.join("scripts", "check_push_authority.py") in result.stderr
    )
    assert (
        os.path.join(".agent", "config", "motor_destination_link.json") in result.stderr
    )
    assert "git checkout main -- scripts/check_push_authority.py" in result.stderr
    assert "motor_root" in result.stderr
    assert "Traceback" not in result.stderr
    if case == "guard_sin_modo":
        assert not (checkout / "motor" / "scripts" / "calls.json").exists()


@pytest.mark.parametrize("rc", [0, 1])
def test_426a_link_bueno_ejecuta_el_guard_del_motor_y_propaga_su_rc(
    tmp_path: Path, rc: int
) -> None:
    """Resuelve el guard del motor enlazado y propaga su rc."""
    checkout = tmp_path / f"link-{rc}"
    checkout.mkdir()
    motor = checkout / "motor"
    calls = _fake_guard(motor, rc)
    _write_link(
        checkout,
        json.dumps({"ticket_prefix": "WOT", "motor_root": str(motor)}),
        encoding="utf-8-sig",
    )

    result = _run_shim(tmp_path, checkout)
    recorded = json.loads(calls.read_text(encoding="utf-8"))

    assert result.returncode == rc
    assert recorded["args"] == ["--native-commit-msg", "COMMIT_MSG"]
    assert Path(recorded["cwd"]).resolve() == checkout.resolve()


@pytest.mark.parametrize("rc", [0, 1])
def test_426a_con_el_fichero_presente_manda_el_del_checkout(
    tmp_path: Path, rc: int
) -> None:
    """Prioriza el guard presente en el checkout sobre el motor enlazado."""
    checkout = tmp_path / f"checkout-{rc}"
    checkout.mkdir()
    checkout_calls = _fake_guard(checkout, rc)
    motor = checkout / "motor"
    motor_calls = _fake_guard(motor, 1 - rc)
    _write_link(
        checkout,
        json.dumps({"ticket_prefix": "WOT", "motor_root": str(motor)}),
    )

    result = _run_shim(tmp_path, checkout)
    recorded = json.loads(checkout_calls.read_text(encoding="utf-8"))

    assert result.returncode == rc
    assert recorded["args"] == ["--native-commit-msg", "COMMIT_MSG"]
    assert Path(recorded["cwd"]).resolve() == checkout.resolve()
    assert not motor_calls.exists()


def test_426a_reinstalar_sustituye_el_shim_anterior(
    tmp_path: Path, monkeypatch
) -> None:
    """Reinstalar sustituye el shim anterior de 421a."""
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    (hooks / "commit-msg").write_text("#!/bin/sh\n# pre-commit\n", encoding="utf-8")
    legacy = hooks / "commit-msg.legacy"
    legacy.write_text(
        "#!/usr/bin/env python\n"
        "# WOT-2026-421a native commit-msg admission shim "
        "(instalado por scripts/check_push_authority.py)\n"
        "import os\n"
        "import subprocess\n"
        "import sys\n"
        "\n"
        'script = os.path.join("scripts", "check_push_authority.py")\n'
        "if not os.path.isfile(script):\n"
        "    sys.exit(0)\n"
        "sys.exit(subprocess.run(\n"
        '    [sys.executable, script, "--native-commit-msg", *sys.argv[1:]],\n'
        "    cwd=os.getcwd(),\n"
        ").returncode)\n",
        encoding="utf-8",
        newline="\n",
    )
    monkeypatch.setattr(cpa, "effective_hooks_dir", lambda _root: hooks)

    assert cpa.install_commit_admission_hook(tmp_path) == 0
    assert legacy.read_bytes() == cpa.COMMIT_ADMISSION_SHIM.encode("utf-8")
    assert cpa.install_commit_admission_hook(tmp_path) == 0
    assert legacy.read_bytes() == cpa.COMMIT_ADMISSION_SHIM.encode("utf-8")


@pytest.mark.parametrize("via", ["fichero", "link"])
@pytest.mark.parametrize(
    ("case", "rc", "expected"),
    [
        ("sin_backlog", 0, "SKIP"),
        ("sin_recibo", 1, "SIN_RECIBO"),
        ("con_recibo", 0, "RECIBO_COHERENTE"),
    ],
)
def test_426a_guard_real_mismo_veredicto_por_fichero_y_por_link(
    tmp_path: Path, via: str, case: str, rc: int, expected: str
) -> None:
    """El shim real conserva el veredicto por fichero y por link."""
    repo = init_repo(tmp_path / f"{via}-{case}")
    motor = Path(__file__).resolve().parents[2]
    if case == "sin_backlog":
        (repo / "README.md").write_text("changed\n", encoding="utf-8", newline="\n")
        git(repo, "add", "README.md")
        message = repo / "COMMIT_MSG"
        message.write_text("sin backlog\n", encoding="utf-8", newline="\n")
    else:
        message = _stage_local_admission(
            repo,
            "WOT-2026-426a",
            "alta local pendiente\n",
        )
        if case == "con_recibo":
            message.write_text(
                _local_valid_receipt_message(repo, "WOT-2026-426a"),
                encoding="utf-8",
                newline="\n",
            )
    if via == "link":
        _write_link(
            repo,
            json.dumps({"ticket_prefix": "WOT", "motor_root": str(motor)}),
        )
        assert not (repo / "scripts" / "check_push_authority.py").exists()
    else:
        local_guard = repo / "scripts" / "check_push_authority.py"
        local_guard.parent.mkdir(parents=True)
        local_guard.write_text(
            "import subprocess\n"
            "import sys\n"
            f"guard = {str(motor / 'scripts' / 'check_push_authority.py')!r}\n"
            "raise SystemExit(subprocess.run([sys.executable, guard, *sys.argv[1:]]).returncode)\n",
            encoding="utf-8",
            newline="\n",
        )

    result = _run_shim(tmp_path, repo)

    assert result.returncode == rc
    assert expected in result.stdout
