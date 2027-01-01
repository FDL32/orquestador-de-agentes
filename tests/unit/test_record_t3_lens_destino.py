"""WOT-2026-184s: the lens registry of a destination with its own team uses its own models.

The panel, the keys and the table are toy ones: changing the real panel, or one line of the
real table, breaks nothing here.
"""

from __future__ import annotations

import copy
import json
import shutil
import subprocess
from pathlib import Path

import pytest
from scripts import check_loop_execution as cle, ensemble_dispatch as ed
from scripts.flight import record_t3_lens as rtl, resolver_asignacion


LOOP, NONCE = "UNI-2", "nonce-184s"
TABLE = {"_nota": "x", "viejo-uno": "nuevo-uno", "viejo-dos": "nuevo-dos"}
KEYS = {
    "BA900": ("opencode", "fijo"),
    "BA901": ("claude", "viejo-uno"),
    "BA902": ("claude", "viejo-dos"),
    "BA911": ("claude", "nuevo-uno"),
    "BA912": ("claude", "nuevo-dos"),
    "BA921": ("anthropic_api", "nuevo-uno"),
}
PANEL = ["BA900", "BA901", "BA902"]


class World:
    """A motor with a toy panel, its flight workspace and two destinations, one with a team."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.motor = tmp_path / "motor"
        self.roots = {name: tmp_path / name for name in ("vuelo", "Toy", "Otro")}
        self.config = copy.deepcopy(ed.load_motor_config())
        self.registry = self.config["ensemble_registry"]["backend_keys"]
        for key, (backend, model) in KEYS.items():
            self.registry[key] = {
                **self.registry["BA273"],
                "backend": backend,
                "model": model,
            }
        self.config["asignaciones"]["lentes_p34"]["candidatos"] = [
            {"backend_key": key} for key in PANEL
        ]
        for authority in ("repo_motor", "repo_destino"):
            self.config["ensemble_registry"]["eligible_coverage"][
                f"MANAGER_REVIEW:{authority}"
            ] = {"backend_keys": PANEL, "min_distinct": 2, "policy": "declared"}
        (self.motor / ".agent/config").mkdir(parents=True)
        self.table(TABLE)
        for root in self.roots.values():
            (root / ".agent/config").mkdir(parents=True)
            link = {
                "motor_root": str(self.motor),
                "destination_root": str(root),
                "motor_workspace_root": str(self.roots["vuelo"]),
            }
            (root / ".agent/config/motor_destination_link.json").write_text(
                json.dumps(link), encoding="utf-8"
            )
        self.team_list('{"destinos": [{"proyecto": "Toy", "siglas": "TOY"}]}')
        self.commit = self._same_commit_everywhere()
        monkeypatch.setattr(rtl, "_load_config", lambda: self.config)
        monkeypatch.setattr(resolver_asignacion, "RAIZ_MOTOR", self.motor)

    def table(self, table: object) -> None:
        """Write the motor's agents.json with this table, or without one."""
        data = {**self.config, "modelos_en_destinos": table}
        if table is None:
            del data["modelos_en_destinos"]
        (self.motor / ".agent/config/agents.json").write_text(
            json.dumps(data), encoding="utf-8"
        )

    def team_list(self, text: str) -> None:
        """Write the list of destinations with a team, in the flight workspace."""
        path = self.roots["vuelo"] / ".agent/config/destinos_con_equipo.json"
        path.write_text(text, encoding="utf-8")

    def _same_commit_everywhere(self) -> str:
        """Commit once and give every root the same repository."""
        first, *others = self.roots.values()
        git = [
            "git",
            "-C",
            str(first),
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@t.invalid",
        ]
        subprocess.run([*git, "init", "-q"], check=True)
        subprocess.run(
            [*git, "commit", "-q", "--allow-empty", "-m", "WOT-2026-184s: codigo"],
            check=True,
        )
        for other in others:
            shutil.copytree(first / ".git", other / ".git")
        done = subprocess.run(
            [*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True
        )
        return done.stdout.strip()

    def eligible(self, key: str, root: str | None) -> int:
        """Run ``check-eligible`` for a key, in a root or without one."""
        where = [] if root is None else ["--project-root", str(self.roots[root])]
        authority = ["--delivery-authority", "repo_destino"]
        return rtl.main(
            [
                "check-eligible",
                "--candidato",
                key,
                "--loop-id",
                LOOP,
                *authority,
                *where,
            ]
        )

    def record(self, key: str, root: str) -> int:
        """Register one lens with the real command; the nonce is emitted once per root."""
        project = self.roots[root]
        if not (project / ".agent/runtime/ensemble/emitted_nonces.jsonl").exists():
            ed.emit_nonce(
                project,
                commit_sha=self.commit,
                loop_id=LOOP,
                issuer_role="orchestrator",
                issuer_backend_key="BA01",
                nonce=NONCE,
            )
        output = project / f"{key}.txt"
        output.write_text(
            f"Incorrecto: hallazgo sustantivo para {NONCE}.\nVEREDICTO: APPROVE",
            encoding="utf-8",
        )
        options = {
            "project-root": project,
            "ticket": "WOT-2026-184s",
            "commit-sha": self.commit,
            "loop-id": LOOP,
            "nonce": NONCE,
            "candidato": key,
            "veredicto": "APPROVE",
            "salida": output,
            "thread-id": "mcp:launch:184s",
        }
        flat = [
            part
            for name, value in options.items()
            for part in (f"--{name}", str(value))
        ]
        return rtl.main(["record", *flat])

    def rows(self, root: str) -> list[dict]:
        """Return the registered rounds of a root."""
        path = self.roots[root] / ".agent/runtime/ensemble/scorecard.jsonl"
        lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
        return [json.loads(line) for line in lines]

    def count(self, root: str) -> dict:
        """Count the rounds of a root, as the close of a session does."""
        return cle.audit(
            self.roots[root],
            commit_shas=[self.commit],
            phase="MANAGER_REVIEW",
            delivery_authority="repo_destino",
            git_root=self.roots[root],
            config=self.config,
        )[0]


def test_184s_the_substitute_is_a_lens_only_where_there_is_a_team(
    tmp_path, monkeypatch, capsys
):
    world = World(tmp_path, monkeypatch)
    assert world.eligible("BA911", "Toy") == 0
    assert capsys.readouterr().out.startswith("ELEGIBLE backend_key=BA911")
    for root in ("vuelo", "Otro", None):
        assert world.eligible("BA911", root) == 1
        assert "candidato invalido" in capsys.readouterr().err
        assert world.eligible("BA901", root) == 0
        assert capsys.readouterr().out.startswith("ELEGIBLE backend_key=BA901")
    for root in ("Toy", "vuelo", "Otro", None):
        assert world.eligible("BA900", root) == 0
        assert capsys.readouterr().out.startswith("ELEGIBLE backend_key=BA900")


def test_184s_a_withdrawn_lens_is_rejected_and_names_the_right_key(
    tmp_path, monkeypatch, capsys
):
    world = World(tmp_path, monkeypatch)
    assert world.eligible("BA901", "Toy") == 1
    assert "registra BA911" in capsys.readouterr().err
    assert world.record("BA902", "Toy") == 1
    assert "registra BA912" in capsys.readouterr().err
    assert world.record("BA921", "Toy") == 1
    assert world.rows("Toy") == []


def test_184s_the_round_says_the_model_and_channel_that_ran_and_counts(
    tmp_path, monkeypatch
):
    world = World(tmp_path, monkeypatch)
    assert [world.record(key, "Toy") for key in ("BA900", "BA911")] == [0, 0]
    row = world.rows("Toy")[1]
    assert (row["backend_key"], row["backend"], row["model"]) == (
        "BA911",
        "claude",
        "nuevo-uno",
    )
    verdict = world.count("Toy")
    assert verdict["ok"] is True
    assert verdict["distinct_backends"] == ["BA900", "BA911"]


def test_184s_the_same_rounds_do_not_count_outside_a_team(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch)
    assert [world.record(key, "Toy") for key in ("BA900", "BA911")] == [0, 0]
    for root in ("vuelo", "Otro"):
        shutil.copytree(
            world.roots["Toy"] / ".agent/runtime", world.roots[root] / ".agent/runtime"
        )
        verdict = world.count(root)
        assert verdict["ok"] is False
        assert verdict["distinct_backends"] == ["BA900"]


def test_184s_the_motor_counts_its_own_lenses_as_before(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch)
    assert [world.record(key, "vuelo") for key in ("BA900", "BA901")] == [0, 0]
    assert world.count("vuelo")["ok"] is True
    shutil.copytree(
        world.roots["vuelo"] / ".agent/runtime", world.roots["Toy"] / ".agent/runtime"
    )
    verdict = world.count("Toy")
    assert verdict["ok"] is False
    assert verdict["distinct_backends"] == ["BA900"]


@pytest.mark.parametrize("case", ["ninguna", "retirada", "dos"])
def test_184s_a_substitute_without_one_key_stops_only_that_lens(
    tmp_path, monkeypatch, capsys, case
):
    world = World(tmp_path, monkeypatch)
    if case == "ninguna":
        world.registry["BA911"]["model"] = "otro"
    elif case == "retirada":
        world.registry["BA911"]["status"] = "deprecated"
    else:
        world.registry["BA913"] = dict(world.registry["BA911"])
    assert world.record("BA901", "Toy") == 1
    assert "no tiene una clave activa" in capsys.readouterr().err
    assert world.record("BA911", "Toy") == 1
    assert [world.record(key, "Toy") for key in ("BA900", "BA912")] == [0, 0]
    verdict = world.count("Toy")
    assert verdict["ok"] is True
    assert verdict["eligible_effective"] == ["BA900", "BA912"]


def test_184s_two_withdrawn_models_can_share_a_substitute(
    tmp_path, monkeypatch, capsys
):
    world = World(tmp_path, monkeypatch)
    world.table({**TABLE, "viejo-dos": "nuevo-uno"})
    assert world.eligible("BA911", "Toy") == 0
    assert capsys.readouterr().out.startswith("ELEGIBLE backend_key=BA911")
    assert world.eligible("BA912", "Toy") == 1
    assert world.count("Toy")["eligible_declared"] == ["BA900", "BA911"]


@pytest.mark.parametrize("case", ["lista", "tabla"])
def test_184s_in_doubt_a_team_registers_nothing_and_the_motor_goes_on(
    tmp_path, monkeypatch, capsys, case
):
    world = World(tmp_path, monkeypatch)
    assert [world.record(key, "Toy") for key in ("BA900", "BA911")] == [0, 0]
    if case == "lista":
        world.team_list("{")
    else:
        world.table(None)
    reason = "no se sabe que lentes van en este destino"
    capsys.readouterr()
    assert world.record("BA900", "Toy") == 1
    assert reason in capsys.readouterr().err
    assert len(world.rows("Toy")) == 2
    verdict = world.count("Toy")
    assert verdict["ok"] is False
    assert reason in verdict["coverage_error"]
    assert [world.record(key, "vuelo") for key in ("BA900", "BA901")] == [0, 0]
    assert world.count("vuelo")["ok"] is True
