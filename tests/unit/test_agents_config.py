"""Tests for agent configuration loader."""

import copy
import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest


# Add project root FIRST, then .agent directory to path for imports.
# This ensures runtime.* modules (from root) are importable before
# .agent modules that depend on them.
_project_root = Path(__file__).parent.parent.parent
_agent_dir = _project_root / ".agent"
if str(_project_root) not in sys.path:
    sys.path.insert(0, str(_project_root))
if str(_agent_dir) not in sys.path:
    sys.path.insert(0, str(_agent_dir))


import agents_config as _agents_config  # noqa: E402
from agents_config import (  # noqa: E402
    MIGRATIONS,
    AgentsConfigError,
    _migrate_1_0_to_1_1,
    _migrate_1_3_to_1_4,
    _validate_ensemble,
    get_backend_args,
    get_backend_config,
    get_backend_for_role,
    get_discovery_method,
    get_model_for_role,
    load_agents_config,
    migrate_agents_config,
    resolve_executable,
)
from runtime.project_root import clear_cache, resolve_project_root  # noqa: E402


# WOT-2026-019o (leccion 024t): las expectativas de la cadena de migraciones se
# DERIVAN del registro, nunca se pinean como snapshot -- un numero/lista fijada
# caduca sola con cada migracion nueva sin que el invariante haya cambiado.
ALL_MIGRATION_IDS = [m.id for m in MIGRATIONS]
LATEST_SCHEMA = MIGRATIONS[-1].to_version


def _stub_migration_report(*, dry_run):
    return SimpleNamespace(applied=[], skipped=[], backups=[])


def test_cli_main_restores_project_root_after_success(monkeypatch, tmp_path):
    previous = str(tmp_path / "previous")
    producer = tmp_path / "producer"
    producer.mkdir()
    monkeypatch.setenv("AGENT_PROJECT_ROOT", previous)
    monkeypatch.setattr(_agents_config, "migrate_agents_config", _stub_migration_report)
    monkeypatch.setattr(
        sys,
        "argv",
        ["agents_config.py", "--migrate", "--dry-run", "--project-root", str(producer)],
    )

    with pytest.raises(SystemExit, match="0"):
        _agents_config._cli_main()
    assert os.environ["AGENT_PROJECT_ROOT"] == previous


def test_cli_main_restores_project_root_after_system_exit(monkeypatch, tmp_path):
    previous = str(tmp_path / "previous")
    producer = tmp_path / "producer"
    producer.mkdir()
    monkeypatch.setenv("AGENT_PROJECT_ROOT", previous)
    monkeypatch.setattr(
        _agents_config,
        "migrate_agents_config",
        lambda **kwargs: (_ for _ in ()).throw(SystemExit(23)),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["agents_config.py", "--migrate", "--project-root", str(producer)],
    )

    with pytest.raises(SystemExit, match="23"):
        _agents_config._cli_main()
    assert os.environ["AGENT_PROJECT_ROOT"] == previous


def test_cli_main_clears_project_root_cache_after_restore(monkeypatch, tmp_path):
    producer = tmp_path / "producer"
    producer.mkdir()
    monkeypatch.delenv("AGENT_PROJECT_ROOT", raising=False)
    clear_cache()

    def _stub_migration_report_resolving(*, dry_run):
        resolve_project_root()
        return _stub_migration_report(dry_run=dry_run)

    monkeypatch.setattr(
        _agents_config, "migrate_agents_config", _stub_migration_report_resolving
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["agents_config.py", "--migrate", "--dry-run", "--project-root", str(producer)],
    )

    with pytest.raises(SystemExit, match="0"):
        _agents_config._cli_main()
    present = "AGENT_PROJECT_ROOT" in os.environ
    assert not present
    assert resolve_project_root() == _project_root.resolve()


VALID_CONFIG = {
    "schema_version": "1.0",
    "backends": {
        "kilo": {
            "executable": "kilo.exe",
            "args": ["run", "--auto"],
            "discovery": {
                "method": "vscode_extension",
                "extension_glob": "kilocode.kilo-code-*",
                "binary_name": "kilo.exe",
                "path_fallback": True,
            },
        },
        "opencode": {
            "executable": "opencode",
            "args": ["run"],
            "discovery": {"method": "path_only"},
        },
    },
    "role_assignments": {"BUILDER": "opencode", "MANAGER": "kilo"},
}

VALID_CONFIG_WITH_MODELS = {
    "schema_version": "1.1",
    "backends": {
        "kilo": {
            "executable": "kilo.exe",
            "args": ["run", "--auto"],
            "discovery": {
                "method": "vscode_extension",
                "extension_glob": "kilocode.kilo-code-*",
                "binary_name": "kilo.exe",
                "path_fallback": True,
            },
        },
        "opencode": {
            "executable": "opencode",
            "args": ["run"],
            "discovery": {"method": "path_only"},
        },
    },
    "role_assignments": {"BUILDER": "opencode", "MANAGER": "kilo"},
    "role_models": {
        "BUILDER": "opencode-go/deepseek-v4-flash",
        "MANAGER": "opencode-go/deepseek-v4-flash",
    },
}


def _create_test_config(tmp_path: Path, config: dict) -> Path:
    """Create a test config file in tmp_path/.agent/config/agents.json."""
    agent_dir = tmp_path / ".agent"
    config_dir = agent_dir / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    config_file = config_dir / "agents.json"
    config_file.write_text(json.dumps(config))
    return tmp_path


class TestLoadAgentsConfig:
    """Test configuration loading and validation."""

    def test_load_valid_config(self, tmp_path):
        """Test loading a valid configuration."""
        project_root = _create_test_config(tmp_path, VALID_CONFIG)

        config = load_agents_config(project_root)
        assert config["schema_version"] == "1.0"
        assert "kilo" in config["backends"]
        assert "opencode" in config["backends"]

    def test_load_missing_file(self, tmp_path):
        """Test error when config file is missing."""
        with pytest.raises(AgentsConfigError, match="not found"):
            load_agents_config(tmp_path)

    def test_load_invalid_json(self, tmp_path):
        """Test error when JSON is invalid."""
        project_root = _create_test_config(tmp_path, {})
        config_file = project_root / ".agent" / "config" / "agents.json"
        config_file.write_text("not valid json")

        with pytest.raises(AgentsConfigError, match="Invalid JSON"):
            load_agents_config(project_root)

    def test_validate_missing_schema_version(self, tmp_path):
        """Test validation fails without schema_version."""
        bad_config = copy.deepcopy(VALID_CONFIG)
        del bad_config["schema_version"]
        project_root = _create_test_config(tmp_path, bad_config)

        with pytest.raises(AgentsConfigError, match="schema_version"):
            load_agents_config(project_root)

    def test_validate_missing_backends(self, tmp_path):
        """Test validation fails without backends."""
        bad_config = copy.deepcopy(VALID_CONFIG)
        del bad_config["backends"]
        project_root = _create_test_config(tmp_path, bad_config)

        with pytest.raises(AgentsConfigError, match="backends"):
            load_agents_config(project_root)

    def test_validate_empty_backends(self, tmp_path):
        """Test validation fails with empty backends."""
        bad_config = copy.deepcopy(VALID_CONFIG)
        bad_config["backends"] = {}
        project_root = _create_test_config(tmp_path, bad_config)

        with pytest.raises(AgentsConfigError, match="cannot be empty"):
            load_agents_config(project_root)

    def test_validate_missing_role_assignments(self, tmp_path):
        """Test validation fails without role_assignments."""
        bad_config = copy.deepcopy(VALID_CONFIG)
        del bad_config["role_assignments"]
        project_root = _create_test_config(tmp_path, bad_config)

        with pytest.raises(AgentsConfigError, match="role_assignments"):
            load_agents_config(project_root)

    def test_validate_unknown_role(self, tmp_path):
        """Test validation fails with unknown role."""
        bad_config = copy.deepcopy(VALID_CONFIG)
        bad_config["role_assignments"] = {"UNKNOWN_ROLE": "kilo"}
        project_root = _create_test_config(tmp_path, bad_config)

        with pytest.raises(AgentsConfigError, match="Unknown role"):
            load_agents_config(project_root)

    def test_validate_role_references_unknown_backend(self, tmp_path):
        """Test validation fails when role references unknown backend."""
        bad_config = copy.deepcopy(VALID_CONFIG)
        bad_config["role_assignments"] = {"BUILDER": "unknown_backend"}
        project_root = _create_test_config(tmp_path, bad_config)

        with pytest.raises(AgentsConfigError, match="unknown backend"):
            load_agents_config(project_root)

    def test_validate_backend_missing_required_key(self, tmp_path):
        """Test validation fails when backend missing required key."""
        bad_config = copy.deepcopy(VALID_CONFIG)
        bad_config["backends"]["kilo"] = {
            "executable": "kilo.exe"
        }  # missing args and discovery
        project_root = _create_test_config(tmp_path, bad_config)

        with pytest.raises(AgentsConfigError, match="missing required key"):
            load_agents_config(project_root)

    def test_validate_backend_args_not_list(self, tmp_path):
        """Test validation fails when args is not a list."""
        bad_config = copy.deepcopy(VALID_CONFIG)
        bad_config["backends"]["kilo"]["args"] = "run --auto"  # should be list
        project_root = _create_test_config(tmp_path, bad_config)

        with pytest.raises(AgentsConfigError, match=r"args.*must be a list"):
            load_agents_config(project_root)

    def test_validate_unknown_discovery_method(self, tmp_path):
        """Test validation fails with unknown discovery method."""
        bad_config = copy.deepcopy(VALID_CONFIG)
        bad_config["backends"]["kilo"]["discovery"]["method"] = "unknown_method"
        project_root = _create_test_config(tmp_path, bad_config)

        with pytest.raises(AgentsConfigError, match="unknown discovery method"):
            load_agents_config(project_root)


class TestGetBackendForRole:
    """Test role to backend lookup."""

    # WOT-2026-026j: get_backend_for_role ahora lee role_mapping (canonico), no
    # role_assignments (legacy basura no-referenciada). El legacy MAYUS se
    # normaliza por transicion. Estos tests se migraron del contrato viejo.
    @patch("agents_config.load_agents_config")
    def test_get_builder_backend(self, mock_load):
        """builder (o BUILDER legacy) resuelve por role_mapping."""
        mock_load.return_value = _config_with_role_mapping(
            {"builder": {"backend": "claude"}}
        )
        assert get_backend_for_role("builder") == "claude"
        assert get_backend_for_role("BUILDER") == "claude"  # legacy normalizado

    @patch("agents_config.load_agents_config")
    def test_get_manager_backend(self, mock_load):
        """manager (o MANAGER legacy) resuelve por role_mapping."""
        mock_load.return_value = _config_with_role_mapping(
            {"manager": {"backend": "nan"}}
        )
        assert get_backend_for_role("manager") == "nan"
        assert get_backend_for_role("MANAGER") == "nan"

    @patch("agents_config.load_agents_config")
    def test_get_unassigned_role(self, mock_load):
        """SUPERVISOR es actor_runtime: get_backend_for_role lo RECHAZA (D4)."""
        mock_load.return_value = _config_with_role_mapping(
            {"manager": {"backend": "claude"}}
        )
        with pytest.raises(AgentsConfigError, match="actor_runtime"):
            get_backend_for_role("SUPERVISOR")


class TestGetBackendConfig:
    """Test backend configuration retrieval."""

    @patch("agents_config.load_agents_config")
    def test_get_kilo_config(self, mock_load):
        """Test getting kilo backend config."""
        mock_load.return_value = VALID_CONFIG
        config = get_backend_config("kilo")
        assert config["executable"] == "kilo.exe"
        assert config["args"] == ["run", "--auto"]

    @patch("agents_config.load_agents_config")
    def test_get_opencode_config(self, mock_load):
        """Test getting opencode backend config."""
        mock_load.return_value = VALID_CONFIG
        config = get_backend_config("opencode")
        assert config["executable"] == "opencode"
        assert config["args"] == ["run"]

    @patch("agents_config.load_agents_config")
    def test_get_unknown_backend(self, mock_load):
        """Test error when backend is unknown."""
        mock_load.return_value = VALID_CONFIG
        with pytest.raises(AgentsConfigError, match="Unknown backend"):
            get_backend_config("unknown")


class TestResolveExecutable:
    """Test executable resolution."""

    @patch("agents_config.load_agents_config")
    def test_resolve_kilo_executable(self, mock_load):
        """Test resolving kilo executable."""
        mock_load.return_value = VALID_CONFIG
        exe = resolve_executable("kilo")
        assert exe == "kilo.exe"

    @patch("agents_config.load_agents_config")
    def test_resolve_opencode_executable(self, mock_load):
        """Test resolving opencode executable."""
        mock_load.return_value = VALID_CONFIG
        exe = resolve_executable("opencode")
        assert exe == "opencode"


class TestGetBackendArgs:
    """Test backend arguments retrieval."""

    @patch("agents_config.load_agents_config")
    def test_get_kilo_args(self, mock_load):
        """Test getting kilo args."""
        mock_load.return_value = VALID_CONFIG
        args = get_backend_args("kilo")
        assert args == ["run", "--auto"]

    @patch("agents_config.load_agents_config")
    def test_get_opencode_args(self, mock_load):
        """Test getting opencode args."""
        mock_load.return_value = VALID_CONFIG
        args = get_backend_args("opencode")
        assert args == ["run"]


class TestGetDiscoveryMethod:
    """Test discovery method retrieval."""

    @patch("agents_config.load_agents_config")
    def test_get_vscode_extension_discovery(self, mock_load):
        """Test getting vscode_extension discovery method."""
        mock_load.return_value = VALID_CONFIG
        method = get_discovery_method("kilo")
        assert method == "vscode_extension"

    @patch("agents_config.load_agents_config")
    def test_get_path_only_discovery(self, mock_load):
        """Test getting path_only discovery method."""
        mock_load.return_value = VALID_CONFIG
        method = get_discovery_method("opencode")
        assert method == "path_only"


class TestGetModelForRole:
    """Test model override retrieval from role_models."""

    # WOT-2026-026j: get_model_for_role ahora lee role_mapping[rol]['model'].
    @patch("agents_config.load_agents_config")
    def test_get_model_with_override(self, mock_load):
        """El modelo del rol viene de role_mapping['manager']['model']."""
        mock_load.return_value = _config_with_role_mapping(
            {"manager": {"backend": "claude", "model": "claude-x"}}
        )
        assert get_model_for_role("MANAGER") == "claude-x"

    @patch("agents_config.load_agents_config")
    def test_get_builder_model_with_override(self, mock_load):
        """El modelo de builder viene de role_mapping['builder']['model']."""
        mock_load.return_value = _config_with_role_mapping(
            {"builder": {"backend": "claude", "model": "builder-m"}}
        )
        assert get_model_for_role("BUILDER") == "builder-m"

    @patch("agents_config.load_agents_config")
    def test_get_model_without_override(self, mock_load):
        """Test getting model returns None when role_models is absent."""
        mock_load.return_value = VALID_CONFIG  # No role_models
        model = get_model_for_role("MANAGER")
        assert model is None

    @patch("agents_config.load_agents_config")
    def test_get_model_partial_override(self, mock_load):
        """Test getting model returns None for role without override."""
        config_partial = copy.deepcopy(VALID_CONFIG_WITH_MODELS)
        config_partial["role_models"] = {"BUILDER": "opencode-go/deepseek-v4-flash"}
        # MANAGER not in role_models
        mock_load.return_value = config_partial
        model = get_model_for_role("MANAGER")
        assert model is None

    @patch("agents_config.load_agents_config")
    def test_get_model_actor_runtime_rechazado(self, mock_load):
        """D4: pedir el modelo de un actor_runtime (SUPERVISOR) -> raise claro."""
        mock_load.return_value = _config_with_role_mapping(
            {"manager": {"backend": "claude"}}
        )
        with pytest.raises(AgentsConfigError, match="actor_runtime"):
            get_model_for_role("SUPERVISOR")

    @patch("agents_config.load_agents_config")
    def test_get_model_role_no_en_mapping_es_none(self, mock_load):
        """Un rol sin entrada en role_mapping -> None (usa default del backend)."""
        mock_load.return_value = _config_with_role_mapping(
            {"manager": {"backend": "claude"}}
        )
        assert get_model_for_role("auditor") is None

    def test_validate_role_models_unknown_role(self, tmp_path):
        """Test validation fails when role_models has unknown role."""
        bad_config = copy.deepcopy(VALID_CONFIG_WITH_MODELS)
        bad_config["role_models"]["UNKNOWN_ROLE"] = "some-model"
        project_root = _create_test_config(tmp_path, bad_config)

        with pytest.raises(AgentsConfigError, match="Unknown role"):
            load_agents_config(project_root)

    def test_validate_role_models_not_object(self, tmp_path):
        """Test validation fails when role_models is not an object."""
        bad_config = copy.deepcopy(VALID_CONFIG_WITH_MODELS)
        bad_config["role_models"] = "invalid"
        project_root = _create_test_config(tmp_path, bad_config)

        with pytest.raises(AgentsConfigError, match=r"role_models.*must be an object"):
            load_agents_config(project_root)


class TestMigrationFramework:
    """Tests for the config migration framework (WP-2026-085)."""

    def test_migrate_idempotent(self, tmp_path):
        """
        Test #1: ejecutar migrate dos veces seguidas → segunda es no-op.

        Before: Config en schema 1.0 sin _migrations.
        During: Primera migración aplica (1.0→1.1→1.2), segunda encuentra _migrations poblado.
        After: Segunda invocación retorna applied=[], skipped=[...], backups=[].
        """
        cfg = tmp_path / "agents.json"
        cfg.write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "backends": {
                        "opencode": {
                            "executable": "opencode",
                            "args": ["run"],
                            "discovery": {"method": "path_only"},
                        }
                    },
                    "role_assignments": {"BUILDER": "opencode"},
                }
            )
        )
        report1 = migrate_agents_config(cfg)
        report2 = migrate_agents_config(cfg)
        assert report1.applied == ALL_MIGRATION_IDS
        assert report2.applied == []
        assert report2.skipped == ALL_MIGRATION_IDS
        assert report2.backups == []

    def test_migrate_creates_timestamped_backup(self, tmp_path):
        """
        Test #2: pre-migracion existe, post-migracion existe agents.json.bak.<ts>.

        Before: Config en schema 1.0 sin backup.
        During: migrate_agents_config crea backup antes de cada migracion (dos migraciones).
        After: backups existen.
        """
        cfg = tmp_path / "agents.json"
        cfg.write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "backends": {
                        "opencode": {
                            "executable": "opencode",
                            "args": ["run"],
                            "discovery": {"method": "path_only"},
                        }
                    },
                    "role_assignments": {"BUILDER": "opencode"},
                }
            )
        )
        report = migrate_agents_config(cfg)
        # un backup por migracion aplicada, derivado del registro (024t). WOT-2026-137b:
        # se cuentan RUTAS DISTINTAS, no entradas de la lista: con el nombre repetido
        # dentro del mismo segundo `len(report.backups)` valia N pero habia 1 solo
        # fichero y el original se perdia (el aserto antiguo pasaba en verde).
        assert len(set(report.backups)) == len(ALL_MIGRATION_IDS)
        assert len(report.backups) == len(ALL_MIGRATION_IDS)
        assert all(b.exists() for b in report.backups)

    def test_migrate_updates_migrations_list(self, tmp_path):
        """
        Test #3: tras aplicar, _migrations contiene los ids de las migraciones.

        Before: Config sin _migrations field.
        During: migrate_agents_config aplica migraciones y actualiza _migrations.
        After: agents.json tiene _migrations: ["1.0_to_1.1", "1.1_to_1.2"] y schema_version: "1.2".
        """
        cfg = tmp_path / "agents.json"
        cfg.write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "backends": {
                        "opencode": {
                            "executable": "opencode",
                            "args": ["run"],
                            "discovery": {"method": "path_only"},
                        }
                    },
                    "role_assignments": {"BUILDER": "opencode"},
                }
            )
        )
        migrate_agents_config(cfg)
        result = json.loads(cfg.read_text())
        assert result["_migrations"] == ALL_MIGRATION_IDS
        assert result["schema_version"] == LATEST_SCHEMA

    def test_legacy_config_without_migrations_field(self, tmp_path):
        """
        Test #4: config ya en la ULTIMA version del registro pero sin _migrations.

        Before: Config en LATEST_SCHEMA (derivada del registro, 024t) sin
                _migrations field.
        During: migrate_agents_config detecta legacy y hace backfill retroactivo.
        After: _migrations poblado con TODOS los ids del registro sin
               re-ejecutar ningun handler.
        """
        cfg = tmp_path / "agents.json"
        # Config ya en la ultima version pero sin _migrations
        cfg.write_text(
            json.dumps(
                {
                    "schema_version": LATEST_SCHEMA,
                    "backends": {
                        "opencode": {
                            "executable": "opencode",
                            "args": ["run"],
                            "discovery": {"method": "path_only"},
                        }
                    },
                    "role_assignments": {"BUILDER": "opencode"},
                    "role_models": {"BUILDER": "x"},
                }
            )
        )
        report = migrate_agents_config(cfg)
        result = json.loads(cfg.read_text())
        assert result["_migrations"] == ALL_MIGRATION_IDS
        assert result["role_models"]["BUILDER"] == "x"  # no overwrite
        assert report.applied == []  # no handler ejecutado
        assert set(ALL_MIGRATION_IDS).issubset(set(report.skipped))

    def test_dry_run_no_writes(self, tmp_path):
        """
        Test #5: --dry-run no toca disco (mtime invariante).

        Before: Config en schema 1.0, mtime registrado.
        During: migrate_agents_config(dry_run=True) simula sin escribir.
        After: mtime invariante, no backup creado, report muestra lo que pasaría.
        """
        cfg = tmp_path / "agents.json"
        cfg.write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "backends": {
                        "opencode": {
                            "executable": "opencode",
                            "args": ["run"],
                            "discovery": {"method": "path_only"},
                        }
                    },
                    "role_assignments": {"BUILDER": "opencode"},
                }
            )
        )
        mtime_before = cfg.stat().st_mtime
        report = migrate_agents_config(cfg, dry_run=True)
        mtime_after = cfg.stat().st_mtime
        assert mtime_before == mtime_after
        # report si muestra lo que pasaria (derivado del registro, 024t)
        assert report.applied == ALL_MIGRATION_IDS
        assert report.backups == []

    def test_migration_handler_pure(self):
        """
        Test #6: _migrate_1_0_to_1_1 no muta el dict input.

        Before: dict config original.
        During: handler crea nuevo dict, no muta input.
        After: input inalterado, output es dict diferente con schema 1.1.
        """
        config = {
            "schema_version": "1.0",
            "backends": {
                "opencode": {
                    "executable": "opencode",
                    "args": ["run"],
                    "discovery": {"method": "path_only"},
                }
            },
            "role_assignments": {"BUILDER": "opencode"},
        }
        config_snapshot = dict(config)
        result = _migrate_1_0_to_1_1(config)
        assert config == config_snapshot  # input no mutado
        assert result is not config
        assert result["schema_version"] == "1.1"

    def test_migrate_from_1_0(self, tmp_path):
        """
        Test #7: migración full 1.0 → LATEST backfill strictness_profile, profiles y role_mapping.

        WOT-2026-026j D3: la cadena ya NO inyecta role_models legacy (ese era el
        defecto 024t). role_models legacy queda como basura no-referenciada; el
        contrato canonico vive en role_mapping (sembrado por 1.3->1.4).

        Before: Config legacy schema 1.0 sin role_models, strictness_profile ni profiles.
        During: migrate_agents_config aplica handlers que backfills todo salvo el legacy.
        After: schema_version LATEST, strictness_profile=standard, profiles con
               minimal/standard/strict, role_mapping canonico, _migrations poblado.
        """
        cfg = tmp_path / "agents.json"
        cfg.write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "backends": {
                        "opencode": {
                            "executable": "opencode",
                            "args": ["run"],
                            "discovery": {"method": "path_only"},
                        }
                    },
                    "role_assignments": {"BUILDER": "opencode"},
                }
            )
        )
        migrate_agents_config(cfg)
        result = json.loads(cfg.read_text())
        assert result["schema_version"] == LATEST_SCHEMA
        assert result["strictness_profile"] == "standard"
        assert "profiles" in result
        assert "minimal" in result["profiles"]
        assert "standard" in result["profiles"]
        assert "strict" in result["profiles"]
        # 1.2 -> 1.3 (WOT-2026-019o): claves ensemble_* backfilled vacias
        assert result["ensemble_profiles"] == {}
        assert result["ensemble_pipelines"] == {}
        assert result["ensemble_private_roots"] == []
        # 1.3 -> 1.4 (WOT-2026-026j): role_mapping canonico sembrado
        assert "role_mapping" in result


class TestSkillAllowlists:
    """Tests for WP-2026-128: skill allowlists validation."""

    def test_load_config_with_skill_allowlists(self, tmp_path):
        """Test loading config with skill_allowlists defined."""
        config_with_allowlists = copy.deepcopy(VALID_CONFIG)
        config_with_allowlists["skill_allowlists"] = {
            "BUILDER": ["/impl", "/tdd"],
            "MANAGER": ["/review"],
        }
        project_root = _create_test_config(tmp_path, config_with_allowlists)
        config = load_agents_config(project_root)
        assert "skill_allowlists" in config
        assert config["skill_allowlists"]["BUILDER"] == ["/impl", "/tdd"]

    def test_validate_skill_allowlists_unknown_role(self, tmp_path):
        """Test validation fails when skill_allowlists has unknown role."""
        bad_config = copy.deepcopy(VALID_CONFIG)
        bad_config["skill_allowlists"] = {"UNKNOWN_ROLE": ["/impl"]}
        project_root = _create_test_config(tmp_path, bad_config)

        with pytest.raises(AgentsConfigError, match="Unknown role"):
            load_agents_config(project_root)

    def test_validate_skill_allowlists_not_list(self, tmp_path):
        """Test validation fails when allowlist is not a list."""
        bad_config = copy.deepcopy(VALID_CONFIG)
        bad_config["skill_allowlists"] = {"BUILDER": "not_a_list"}
        project_root = _create_test_config(tmp_path, bad_config)

        with pytest.raises(AgentsConfigError, match="must be a list"):
            load_agents_config(project_root)

    def test_validate_skill_allowlists_not_object(self, tmp_path):
        """Test validation fails when skill_allowlists is not an object."""
        bad_config = copy.deepcopy(VALID_CONFIG)
        bad_config["skill_allowlists"] = "invalid"
        project_root = _create_test_config(tmp_path, bad_config)

        with pytest.raises(AgentsConfigError, match="must be an object"):
            load_agents_config(project_root)

    def test_load_config_without_skill_allowlists_retrocompatible(self, tmp_path):
        """Test config without skill_allowlists loads fine (retrocompatible)."""
        project_root = _create_test_config(tmp_path, VALID_CONFIG)
        config = load_agents_config(project_root)
        assert "skill_allowlists" not in config  # Not required


class TestStrictnessProfiles:
    """Tests for WP-2026-154: strictness profiles and schema 1.2."""

    def test_migrate_1_1_to_1_2_handler(self):
        """Test _migrate_1_1_to_1_2 backfills strictness_profile and profiles."""
        from agents_config import _migrate_1_1_to_1_2

        config = {
            "schema_version": "1.1",
            "backends": {
                "opencode": {
                    "executable": "opencode",
                    "args": ["run"],
                    "discovery": {"method": "path_only"},
                }
            },
            "role_assignments": {"BUILDER": "opencode"},
        }
        result = _migrate_1_1_to_1_2(config)
        assert result["schema_version"] == "1.2"
        assert result["strictness_profile"] == "standard"
        assert "profiles" in result
        assert "minimal" in result["profiles"]
        assert "standard" in result["profiles"]
        assert "strict" in result["profiles"]
        assert config["schema_version"] == "1.1"  # input not mutated

    def test_load_config_with_strictness_profile(self, tmp_path):
        """Test loading config with strictness_profile defined."""
        config_with_profile = copy.deepcopy(VALID_CONFIG)
        config_with_profile["schema_version"] = "1.2"
        config_with_profile["strictness_profile"] = "strict"
        config_with_profile["profiles"] = {
            "minimal": {"description": "minimal"},
            "standard": {"description": "standard"},
            "strict": {"description": "strict"},
        }
        project_root = _create_test_config(tmp_path, config_with_profile)
        config = load_agents_config(project_root)
        assert config["strictness_profile"] == "strict"

    def test_validate_strictness_profile_invalid(self, tmp_path):
        """Test validation fails when strictness_profile is invalid."""
        bad_config = copy.deepcopy(VALID_CONFIG)
        bad_config["schema_version"] = "1.2"
        bad_config["strictness_profile"] = "invalid_profile"
        bad_config["profiles"] = {
            "minimal": {},
            "standard": {},
            "strict": {},
        }
        project_root = _create_test_config(tmp_path, bad_config)

        with pytest.raises(AgentsConfigError, match="Invalid 'strictness_profile'"):
            load_agents_config(project_root)

    def test_validate_profiles_missing_required(self, tmp_path):
        """Test validation fails when profiles missing required profile."""
        bad_config = copy.deepcopy(VALID_CONFIG)
        bad_config["schema_version"] = "1.2"
        bad_config["strictness_profile"] = "standard"
        bad_config["profiles"] = {
            "minimal": {},
            # missing standard and strict
        }
        project_root = _create_test_config(tmp_path, bad_config)

        with pytest.raises(AgentsConfigError, match="Missing required profile"):
            load_agents_config(project_root)

    def test_validate_profiles_not_object(self, tmp_path):
        """Test validation fails when profiles is not an object."""
        bad_config = copy.deepcopy(VALID_CONFIG)
        bad_config["schema_version"] = "1.2"
        bad_config["strictness_profile"] = "standard"
        bad_config["profiles"] = "invalid"
        project_root = _create_test_config(tmp_path, bad_config)

        with pytest.raises(AgentsConfigError, match="Invalid 'profiles'"):
            load_agents_config(project_root)

    def test_get_strictness_profile_default(self, tmp_path, monkeypatch):
        """Test get_strictness_profile returns 'standard' as default."""
        from agents_config import get_strictness_profile

        config = {
            "schema_version": "1.2",
            "backends": {
                "opencode": {
                    "executable": "opencode",
                    "args": ["run"],
                    "discovery": {"method": "path_only"},
                }
            },
            "role_assignments": {"BUILDER": "opencode"},
        }
        # No strictness_profile defined → default to standard
        assert get_strictness_profile(config) == "standard"

    def test_get_strictness_profile_explicit(self, tmp_path):
        """Test get_strictness_profile returns configured value."""
        from agents_config import get_strictness_profile

        config = {
            "schema_version": "1.2",
            "backends": {
                "opencode": {
                    "executable": "opencode",
                    "args": ["run"],
                    "discovery": {"method": "path_only"},
                }
            },
            "role_assignments": {"BUILDER": "opencode"},
            "strictness_profile": "strict",
            "profiles": {
                "minimal": {},
                "standard": {},
                "strict": {},
            },
        }
        assert get_strictness_profile(config) == "strict"

    def test_get_profile_config(self, tmp_path):
        """Test get_profile_config returns profile configuration."""
        from agents_config import get_profile_config

        config = {
            "schema_version": "1.2",
            "backends": {
                "opencode": {
                    "executable": "opencode",
                    "args": ["run"],
                    "discovery": {"method": "path_only"},
                }
            },
            "role_assignments": {"BUILDER": "opencode"},
            "strictness_profile": "minimal",
            "profiles": {
                "minimal": {"write_roots": ["src"], "blocked_command_patterns": []},
                "standard": {"write_roots": [], "blocked_command_patterns": []},
                "strict": {"write_roots": [], "blocked_command_patterns": ["rm -rf"]},
            },
        }
        # Explicit profile name
        minimal_config = get_profile_config("minimal", config)
        assert minimal_config["write_roots"] == ["src"]

        # Default to configured profile
        default_config = get_profile_config(config=config)
        assert default_config == minimal_config

    def test_get_profile_config_unknown_profile(self, tmp_path):
        """Test get_profile_config raises on unknown profile."""
        from agents_config import get_profile_config

        config = {
            "schema_version": "1.2",
            "backends": {
                "opencode": {
                    "executable": "opencode",
                    "args": ["run"],
                    "discovery": {"method": "path_only"},
                }
            },
            "role_assignments": {"BUILDER": "opencode"},
            "profiles": {
                "minimal": {},
                "standard": {},
                "strict": {},
            },
        }
        with pytest.raises(AgentsConfigError, match="Unknown strictness profile"):
            get_profile_config("nonexistent", config)


# --------------------------------------------------------------------------- #
# WOT-2026-026j: rediseno de taxonomia de roles. role_mapping canonico (roles en
# MINUSCULA), cascada local->versionado->default, migracion que corta el legacy
# en origen, SUPERVISOR como actor_runtime aparte, barrera = SCHEMA FAIL-CLOSED.
# Cada test fija una barrera del DoD; el nombre dice que mutation cubre.
# --------------------------------------------------------------------------- #


def _config_with_role_mapping(role_mapping: dict, extra: dict | None = None) -> dict:
    """Config valido minimo que declara role_mapping (schema 1.4)."""
    cfg = {
        "schema_version": "1.4",
        "backends": {
            "claude": {
                "executable": "claude",
                "args": ["run"],
                "discovery": {"method": "path_only"},
            },
            "codex": {
                "executable": "codex.cmd",
                "args": ["exec"],
                "discovery": {"method": "path_only"},
            },
            "nan": {
                "executable": "nan",
                "args": ["run"],
                "discovery": {"method": "path_only"},
            },
        },
        "role_assignments": {"BUILDER": "claude"},
        "role_mapping": role_mapping,
    }
    if extra:
        cfg.update(extra)
    return cfg


class TestRoleMappingSchemaFailClosed:
    """D1/D4: el schema RECHAZA claves de role_mapping fuera del enum canonico."""

    def test_canonical_roles_accepted(self, tmp_path):
        """H4: los 6 roles canonicos validan Y resuelven al backend esperado.

        Antes era floor assertion (`assert path.exists()`, satisfecha aunque el
        role_mapping se ignorara). Ahora aserta las 6 claves canonicas efectivas
        (WOT-2026-098b anadio "revisor") y que 'manager' resuelve a su backend
        -- muerde si la cascada se rompe.
        """
        cfg = _config_with_role_mapping(
            {
                "orchestrator": {"backend": "claude"},
                "manager": {"backend": "codex"},
                "builder": {"backend": "claude"},
                "auditor": {"backend": "codex"},
                "challenger": {"backend": "nan"},
                "revisor": {"backend": "nan"},
            }
        )
        _create_test_config(tmp_path, cfg)
        config = load_agents_config(tmp_path)
        assert set(config["role_mapping"].keys()) == {
            "orchestrator",
            "manager",
            "builder",
            "auditor",
            "challenger",
            "revisor",
        }
        assert get_backend_for_role("manager", config) == "codex"

    def test_role_mapping_rejects_supervisor(self, tmp_path):
        """M-schema: SUPERVISOR dentro de role_mapping -> FALLA (es actor_runtime)."""
        cfg = _config_with_role_mapping(
            {"manager": {"backend": "claude"}, "SUPERVISOR": {"backend": "claude"}}
        )
        _create_test_config(tmp_path, cfg)
        with pytest.raises(AgentsConfigError, match="role_mapping"):
            load_agents_config(tmp_path)

    def test_role_mapping_rejects_unknown_key(self, tmp_path):
        """M-schema: una clave arbitraria fuera del enum -> FALLA fail-closed."""
        cfg = _config_with_role_mapping(
            {"manager": {"backend": "claude"}, "foo": {"backend": "claude"}}
        )
        _create_test_config(tmp_path, cfg)
        with pytest.raises(AgentsConfigError, match="role_mapping"):
            load_agents_config(tmp_path)

    def test_role_mapping_rejects_uppercase_legacy(self, tmp_path):
        """M-schema: los roles MAYUS legacy NO valen en role_mapping (solo minuscula)."""
        cfg = _config_with_role_mapping({"MANAGER": {"backend": "claude"}})
        _create_test_config(tmp_path, cfg)
        with pytest.raises(AgentsConfigError, match="role_mapping"):
            load_agents_config(tmp_path)


class TestRoleMappingCascade:
    """D2: get_*_for_role resuelven local -> versionado -> default REAL."""

    def test_versionado_gana_sin_local(self, tmp_path):
        """Nivel 2: sin agents.local.json, se lee el role_mapping versionado."""
        cfg = _config_with_role_mapping(
            {"manager": {"backend": "claude", "model": "claude-x"}}
        )
        _create_test_config(tmp_path, cfg)
        config = load_agents_config(tmp_path)
        assert get_model_for_role("manager", config) == "claude-x"
        assert get_backend_for_role("manager", config) == "claude"

    def test_local_gana_sobre_versionado(self, tmp_path):
        """M-cascada-local: agents.local.json sobrescribe el modelo/backend versionado."""
        cfg = _config_with_role_mapping(
            {"manager": {"backend": "claude", "model": "versionado-Y"}}
        )
        _create_test_config(tmp_path, cfg)
        # agents.local.json junto al agents.json versionado
        local = tmp_path / ".agent" / "config" / "agents.local.json"
        local.write_text(
            json.dumps(
                {"role_mapping": {"manager": {"backend": "nan", "model": "local-X"}}}
            ),
            encoding="utf-8",
        )
        config = load_agents_config(tmp_path)
        assert get_model_for_role("manager", config) == "local-X"
        assert get_backend_for_role("manager", config) == "nan"

    def test_model_default_es_none_sin_override(self, tmp_path):
        """Nivel 3 modelo: rol sin entrada -> None (backend usa su default)."""
        cfg = _config_with_role_mapping({"manager": {"backend": "claude"}})
        _create_test_config(tmp_path, cfg)
        config = load_agents_config(tmp_path)
        assert get_model_for_role("auditor", config) is None

    def test_backend_default_devuelve_el_backend_centinela(self, tmp_path):
        """M-cascada-default: rol ausente CON backend 'default' -> 'default'.

        Con dientes: backends declara el centinela 'default'; auditor no esta en
        role_mapping -> get_backend_for_role DEBE devolver 'default' (nivel 3).
        Si se desactiva el fallback de nivel 3, lanza -> el test cae.
        """
        cfg = _config_with_role_mapping({"manager": {"backend": "claude"}})
        cfg["backends"]["default"] = {
            "executable": "default-be",
            "args": [],
            "discovery": {"method": "path_only"},
        }
        _create_test_config(tmp_path, cfg)
        config = load_agents_config(tmp_path)
        assert get_backend_for_role("auditor", config) == "default"

    def test_backend_sin_default_lanza_claro(self, tmp_path):
        """Nivel 3 sin default: no inventar backend -> AgentsConfigError claro."""
        cfg = _config_with_role_mapping({"manager": {"backend": "claude"}})
        _create_test_config(tmp_path, cfg)
        config = load_agents_config(tmp_path)
        with pytest.raises(AgentsConfigError, match="auditor"):
            get_backend_for_role("auditor", config)


class TestRoleRejectionH2H3:
    """H2/H3: get_*_for_role rechaza roles no-canonicos y normaliza case."""

    def test_typo_role_rechazado_no_degrada_a_default(self, tmp_path):
        """H2 [BLOQUEANTE]: un typo ('BUILDERR') NO cae al centinela 'default'.

        Con dientes: backends declara 'default'; sin la barrera H2 el typo
        degrada silencioso a 'default'. La barrera exige raise que cite el rol.
        """
        cfg = _config_with_role_mapping({"manager": {"backend": "claude"}})
        cfg["backends"]["default"] = {
            "executable": "default-be",
            "args": [],
            "discovery": {"method": "path_only"},
        }
        _create_test_config(tmp_path, cfg)
        config = load_agents_config(tmp_path)
        with pytest.raises(AgentsConfigError, match="BUILDERR"):
            get_backend_for_role("BUILDERR", config)

    def test_typo_role_rechazado_en_get_model(self, tmp_path):
        """H2: get_model_for_role tambien rechaza el rol invalido (no None mudo)."""
        cfg = _config_with_role_mapping({"manager": {"backend": "claude"}})
        _create_test_config(tmp_path, cfg)
        config = load_agents_config(tmp_path)
        with pytest.raises(AgentsConfigError, match="notarole"):
            get_model_for_role("notarole", config)

    def test_actor_runtime_case_insensitive(self, tmp_path):
        """H3: 'supervisor' minuscula tambien se rechaza como actor_runtime."""
        cfg = _config_with_role_mapping({"manager": {"backend": "claude"}})
        _create_test_config(tmp_path, cfg)
        config = load_agents_config(tmp_path)
        with pytest.raises(AgentsConfigError, match="actor_runtime"):
            get_backend_for_role("supervisor", config)
        with pytest.raises(AgentsConfigError, match="actor_runtime"):
            get_model_for_role("supervisor", config)

    def test_legacy_uppercase_manager_sigue_resolviendo(self, tmp_path):
        """H2 no rompe la transicion: 'MANAGER' legacy sigue normalizando a canonico."""
        cfg = _config_with_role_mapping(
            {"manager": {"backend": "codex", "model": "m-x"}}
        )
        _create_test_config(tmp_path, cfg)
        config = load_agents_config(tmp_path)
        assert get_backend_for_role("MANAGER", config) == "codex"
        assert get_model_for_role("MANAGER", config) == "m-x"


class TestMigrationCutsLegacyD3:
    """D3: la migracion corta el legacy en ORIGEN y siembra role_mapping."""

    def test_1_0_to_1_1_no_inyecta_legacy_model(self):
        """M-migracion (unidad): _migrate_1_0_to_1_1 NO siembra role_models legacy.

        Con dientes: restaurar la inyeccion de 'opencode-go/deepseek-v4-flash'
        en el handler hace caer este assert.
        """
        result = _migrate_1_0_to_1_1({"schema_version": "1.0"})
        assert result["schema_version"] == "1.1"
        assert "role_models" not in result

    def test_1_3_to_1_4_siembra_role_mapping_canonico(self):
        """D3: _migrate_1_3_to_1_4 siembra role_mapping con claves canonicas."""
        result = _migrate_1_3_to_1_4({"schema_version": "1.3"})
        assert result["schema_version"] == "1.4"
        assert "role_mapping" in result
        assert set(result["role_mapping"].keys()) <= {
            "orchestrator",
            "manager",
            "builder",
            "auditor",
            "challenger",
        }

    def test_invariante_024t_install_fresco_sin_legacy(self, tmp_path):
        """INVARIANTE 024t: install fresco 1.0->1.4 -> 0 apariciones del legacy.

        Criterio INVARIANTE (no 'hoy N hits'): el string legacy no debe aparecer
        en NINGUNA parte del config migrado, ni en role_mapping ni en role_models.
        Con dientes: si el handler 1.0->1.1 vuelve a inyectarlo, el conteo sube.
        """
        cfg = tmp_path / "agents.json"
        cfg.write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "backends": {
                        "opencode": {
                            "executable": "opencode",
                            "args": ["run"],
                            "discovery": {"method": "path_only"},
                        }
                    },
                    "role_assignments": {"BUILDER": "opencode"},
                }
            )
        )
        migrate_agents_config(cfg)
        migrated_text = cfg.read_text()
        assert migrated_text.count("opencode-go/deepseek-v4-flash") == 0


class TestRealAgentsJsonContract:
    """H1/D4/M-challenger: el agents.json REAL cumple el contrato canonico."""

    @staticmethod
    def _real_config() -> dict:
        real_path = _project_root / ".agent" / "config" / "agents.json"
        return load_agents_config(real_path.parent.parent.parent)

    def test_real_config_declara_role_mapping_manager(self):
        """H1: role_mapping['manager'] existe en el config real (no cae a default)."""
        config = self._real_config()
        assert "role_mapping" in config
        assert "manager" in config["role_mapping"]
        # get_backend_for_role('manager') resuelve al backend real, no al centinela
        assert get_backend_for_role("manager", config) != "default"

    def test_real_config_declara_actor_runtime_supervisor(self):
        """D4: el config real declara actor_runtime con SUPERVISOR."""
        config = self._real_config()
        assert "actor_runtime" in config
        assert "SUPERVISOR" in config["actor_runtime"]

    def test_challenger_referencia_ensemble_profiles_no_copia_inline(self):
        """M-challenger: challenger REFERENCIA ensemble_profiles, no copia los 4 nan.

        Con dientes: si alguien inserta una copia inline de un perfil nan
        (api_base_url / api_key_env / backend_key) dentro de role_mapping,
        el assert cae. El dueno de los perfiles sigue siendo ensemble_profiles.
        """
        config = self._real_config()
        challenger = config["role_mapping"]["challenger"]
        inline_profile_markers = {"api_base_url", "api_key_env", "backend_key"}
        assert not (inline_profile_markers & set(challenger.keys())), (
            "challenger no debe copiar inline los perfiles nan; debe REFERENCIAR "
            "ensemble_profiles"
        )
        # La referencia apunta a ensemble_profiles reales
        ref = challenger.get("ensemble_profiles_ref", [])
        assert ref, "challenger debe declarar ensemble_profiles_ref"
        for profile_name in ref:
            assert profile_name in config["ensemble_profiles"], (
                f"challenger referencia perfil inexistente '{profile_name}'"
            )


_AGENTS_CONFIG_CLI = _agent_dir / "agents_config.py"
_FIXED_NOW = datetime(2026, 11, 3, 12, 0, 0, tzinfo=timezone.utc)


def _legacy_1_0_config() -> dict:
    """Config minima en schema 1.0 (antes de TODAS las migraciones)."""
    return {
        "schema_version": "1.0",
        "backends": {
            "opencode": {
                "executable": "opencode",
                "args": ["run"],
                "discovery": {"method": "path_only"},
            }
        },
        "role_assignments": {"BUILDER": "opencode"},
    }


def _make_project(root: Path, config: dict) -> Path:
    """Crea <root>/.agent/config/agents.json y devuelve su ruta."""
    cfg_dir = root / ".agent" / "config"
    cfg_dir.mkdir(parents=True)
    cfg = cfg_dir / "agents.json"
    cfg.write_text(json.dumps(config), encoding="utf-8")
    return cfg


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _run_cli(args: list[str], env_root: Path | None) -> subprocess.CompletedProcess:
    """Ejecuta agents_config.py como en produccion (subprocess, ruta real)."""
    env = {k: v for k, v in os.environ.items() if k != "AGENT_PROJECT_ROOT"}
    if env_root is not None:
        env["AGENT_PROJECT_ROOT"] = str(env_root)
    return subprocess.run(
        [sys.executable, str(_AGENTS_CONFIG_CLI), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


class TestLensClass210a:
    """WOT-2026-210a: lens_class is explicit on profiles and backend keys."""

    def test_real_config_declares_valid_lens_class_everywhere(self):
        """Before: load the versioned JSON directly.

        During: inspect every ensemble profile and registry backend key.
        After: every entry has exactly one supported lens class and its value
        agrees with the declared backend.
        """
        config = json.loads(
            (_project_root / ".agent" / "config" / "agents.json").read_text(
                encoding="utf-8"
            )
        )
        allowed = {"verificadora", "texto"}
        missing = []
        wrong = []
        for name, profile in config["ensemble_profiles"].items():
            expected = "verificadora" if profile["backend"] == "opencode" else "texto"
            if profile.get("lens_class") not in allowed:
                missing.append(name)
            elif profile["lens_class"] != expected:
                wrong.append((name, profile["lens_class"], expected))
        for name, entry in config["ensemble_registry"]["backend_keys"].items():
            expected = "verificadora" if entry["backend"] == "opencode" else "texto"
            if entry.get("lens_class") not in allowed:
                missing.append(f"backend_key:{name}")
            elif entry["lens_class"] != expected:
                wrong.append((f"backend_key:{name}", entry["lens_class"], expected))
        assert not missing, f"entries sin lens_class valido: {missing}"
        assert not wrong, f"lens_class incoherente con backend: {wrong}"

    def test_profile_without_lens_class_is_rejected(self):
        """Before: use a real profile shape and remove its classification.

        During: invoke the production profile validator directly.
        After: missing lens_class raises the schema error.
        """
        from agents_config import _validate_ensemble_profile

        config = json.loads(
            (_project_root / ".agent" / "config" / "agents.json").read_text(
                encoding="utf-8"
            )
        )
        profile = copy.deepcopy(config["ensemble_profiles"]["proposer_claude"])
        profile.pop("lens_class", None)
        with pytest.raises(AgentsConfigError, match="lens_class"):
            _validate_ensemble_profile(
                "synthetic_missing_lens", profile, config["backends"]
            )

    @pytest.mark.parametrize("invalid", ["verificador", "admin"])
    def test_profile_unknown_lens_class_is_rejected(self, invalid):
        """Before: start from a valid profile.

        During: replace lens_class with an out-of-domain value.
        After: validation fails closed and names lens_class.
        """
        from agents_config import _validate_ensemble_profile

        config = json.loads(
            (_project_root / ".agent" / "config" / "agents.json").read_text(
                encoding="utf-8"
            )
        )
        profile = copy.deepcopy(config["ensemble_profiles"]["proposer_claude"])
        profile["lens_class"] = invalid
        with pytest.raises(AgentsConfigError, match="lens_class"):
            _validate_ensemble_profile(
                "synthetic_invalid_lens", profile, config["backends"]
            )

    @pytest.mark.parametrize("missing_or_invalid", [None, "admin"])
    def test_backend_key_lens_class_is_rejected(self, missing_or_invalid):
        """Before: copy a real backend-key registry entry.

        During: omit or corrupt its lens_class and validate the ensemble.
        After: the registry schema rejects both states.
        """
        from agents_config import _validate_ensemble

        config = json.loads(
            (_project_root / ".agent" / "config" / "agents.json").read_text(
                encoding="utf-8"
            )
        )
        synthetic = copy.deepcopy(config)
        entry = synthetic["ensemble_registry"]["backend_keys"]["BA01"]
        if missing_or_invalid is None:
            entry.pop("lens_class", None)
        else:
            entry["lens_class"] = missing_or_invalid
        with pytest.raises(AgentsConfigError, match="lens_class"):
            _validate_ensemble(
                synthetic, _project_root / ".agent" / "config" / "agents.json"
            )

    def test_valid_profile_lens_class_is_accepted(self):
        """Before: use an opencode profile with its expected class.

        During: validate the profile without mutation.
        After: no AgentsConfigError is raised.
        """
        from agents_config import _validate_ensemble_profile

        config = json.loads(
            (_project_root / ".agent" / "config" / "agents.json").read_text(
                encoding="utf-8"
            )
        )
        profile = copy.deepcopy(
            config["ensemble_profiles"]["challenger_opencode_deepseek_flash"]
        )
        _validate_ensemble_profile("synthetic_valid_lens", profile, config["backends"])


class TestContextoUmbralSalto229l:
    """WOT-2026-229l: contexto opcional y umbral de salto por candidato."""

    @staticmethod
    def _real_config() -> tuple[dict, Path]:
        """Before: the versioned agents.json exists. During: load a fresh copy. After: return config and its path."""
        path = _project_root / ".agent" / "config" / "agents.json"
        return json.loads(path.read_text(encoding="utf-8")), path

    def test_valid_contexto_is_optional_and_accepted(self):
        """Before: use the real registry. During: add valid data once and leave it absent once. After: both configurations validate."""
        config, config_path = self._real_config()
        config["ensemble_registry"]["backend_keys"]["BA256"]["contexto"] = {
            "ventana": 200000,
            "salto": 170000,
            "salida_max": 32000,
        }
        _validate_ensemble(config, config_path)

        without_contexto, config_path = self._real_config()
        without_contexto["ensemble_registry"]["backend_keys"]["BA256"].pop(
            "contexto", None
        )
        _validate_ensemble(without_contexto, config_path)

    @pytest.mark.parametrize(
        "contexto",
        [
            [],
            {"desconocida": 1},
            {"ventana": True},
            {"ventana": 0},
            {"ventana": "200000"},
            {"ventana": 200000, "salto": True},
            {"ventana": 200000, "salto": "170000"},
            {"salto": 170000},
            {"ventana": 170000, "salto": 170000},
            {"ventana": 170000, "salto": 170001},
            {"ventana": 200000, "salida_max": 0},
            {"ventana": 200000, "salida_max": True},
        ],
    )
    def test_invalid_contexto_fails_closed_and_names_backend_key_and_field(
        self, contexto
    ):
        """Before: start from the real registry. During: inject one malformed contexto. After: validation raises an actionable schema error."""
        config, config_path = self._real_config()
        config["ensemble_registry"]["backend_keys"]["BA256"]["contexto"] = contexto
        with pytest.raises(AgentsConfigError, match=r"BA256.*contexto"):
            _validate_ensemble(config, config_path)


class TestMigrationBackupsNeverCollide:
    """WOT-2026-137b C4: los backups del migrate no se pisan (perdida de datos medida)."""

    def test_same_second_migrations_keep_the_original_recoverable(self, tmp_path):
        """El reloj congelado reproduce el caso: 4 migraciones en el MISMO segundo.

        Before: agents.json en 1.0; datetime.now() devuelve siempre el mismo instante.
        During: migrate_agents_config aplica todas las migraciones, una copia previa cada una.
        After: tantos ficheros distintos como migraciones y el primero conserva el
            contenido ORIGINAL (schema 1.0), no el estado intermedio.
        """
        cfg = tmp_path / "agents.json"
        cfg.write_text(json.dumps(_legacy_1_0_config()), encoding="utf-8")
        with patch("agents_config.datetime") as fake_dt:
            fake_dt.now.return_value = _FIXED_NOW
            report = migrate_agents_config(cfg)
        assert len(set(report.backups)) == len(ALL_MIGRATION_IDS)
        assert all(b.exists() for b in report.backups)
        on_disk = sorted(tmp_path.glob("agents.json.bak.*"))
        assert len(on_disk) == len(ALL_MIGRATION_IDS)
        first = json.loads(report.backups[0].read_text(encoding="utf-8"))
        assert first["schema_version"] == "1.0"
        assert "_migrations" not in first

    def test_existing_backup_with_the_same_name_is_never_overwritten(self, tmp_path):
        """Un .bak previo con el nombre que tocaria NO se sobrescribe (otra corrida).

        Before: ya existe agents.json.bak.<ts> con contenido centinela.
        During: migrate con el reloj congelado en ese mismo <ts>.
        After: el centinela intacto y el backup nuevo en otra ruta.
        """
        cfg = tmp_path / "agents.json"
        cfg.write_text(json.dumps(_legacy_1_0_config()), encoding="utf-8")
        stamp = _FIXED_NOW.strftime("%Y%m%dT%H%M%SZ")
        sentinel = tmp_path / f"agents.json.bak.{stamp}"
        sentinel.write_text("CENTINELA", encoding="utf-8")
        with patch("agents_config.datetime") as fake_dt:
            fake_dt.now.return_value = _FIXED_NOW
            report = migrate_agents_config(cfg)
        assert sentinel.read_text(encoding="utf-8") == "CENTINELA"
        assert sentinel not in report.backups
        assert len(set(report.backups)) == len(ALL_MIGRATION_IDS)

    def test_failed_copy_leaves_no_empty_placeholder_and_no_migration(self, tmp_path):
        """Si la copia del backup falla, no queda un .bak vacio engañoso y no se migra.

        Before: agents.json 1.0; shutil.copy2 lanza OSError.
        During: la reserva exclusiva ya creo el nombre; la rama de error lo borra.
        After: OSError propagado, ningun agents.json.bak.* y el fichero intacto.
        """
        cfg = tmp_path / "agents.json"
        cfg.write_text(json.dumps(_legacy_1_0_config()), encoding="utf-8")
        before = _sha(cfg)
        with (
            patch("agents_config.shutil.copy2", side_effect=OSError("disco lleno")),
            pytest.raises(OSError, match="disco lleno"),
        ):
            migrate_agents_config(cfg)
        assert list(tmp_path.glob("agents.json.bak.*")) == []
        assert _sha(cfg) == before

    def test_dry_run_creates_no_backup_and_does_not_write(self, tmp_path):
        """--dry-run: ni backup ni escritura (hash antes == despues)."""
        cfg = tmp_path / "agents.json"
        cfg.write_text(json.dumps(_legacy_1_0_config()), encoding="utf-8")
        before = _sha(cfg)
        with patch("agents_config.datetime") as fake_dt:
            fake_dt.now.return_value = _FIXED_NOW
            report = migrate_agents_config(cfg, dry_run=True)
        assert report.backups == []
        assert report.applied == ALL_MIGRATION_IDS
        assert _sha(cfg) == before
        assert list(tmp_path.glob("agents.json.bak.*")) == []


class TestMigrateCliProjectRoot:
    """WOT-2026-137b C1: --project-root en el CLI del migrate (hoy rc 2)."""

    def test_flag_targets_the_given_project_not_the_env_project(self, tmp_path):
        """--project-root GANA al entorno y el motor propio queda intacto.

        Before: destino con agents.json 1.0; AGENT_PROJECT_ROOT apunta a un senuelo.
        During: --migrate --project-root <destino>.
        After: rc 0, el destino migrado, el senuelo y el agents.json del motor intactos.
        """
        target = _make_project(tmp_path / "destino", _legacy_1_0_config())
        decoy = _make_project(tmp_path / "senuelo", _legacy_1_0_config())
        motor_cfg = _agent_dir / "config" / "agents.json"
        decoy_before, motor_before = _sha(decoy), _sha(motor_cfg)
        result = _run_cli(
            ["--migrate", "--project-root", str(tmp_path / "destino")],
            env_root=tmp_path / "senuelo",
        )
        assert result.returncode == 0, result.stderr
        report = json.loads(result.stdout)
        assert report["applied"] == ALL_MIGRATION_IDS
        assert json.loads(target.read_text(encoding="utf-8"))["schema_version"] == (
            LATEST_SCHEMA
        )
        assert _sha(decoy) == decoy_before
        assert _sha(motor_cfg) == motor_before

    def test_flag_dry_run_does_not_write(self, tmp_path):
        """--migrate --dry-run --project-root: rc 0, dry_run true, hash intacto."""
        target = _make_project(tmp_path / "destino", _legacy_1_0_config())
        before = _sha(target)
        result = _run_cli(
            ["--migrate", "--dry-run", "--project-root", str(tmp_path / "destino")],
            env_root=None,
        )
        assert result.returncode == 0, result.stderr
        report = json.loads(result.stdout)
        assert report["dry_run"] is True
        assert report["applied"] == ALL_MIGRATION_IDS
        assert _sha(target) == before
        assert list((tmp_path / "destino" / ".agent" / "config").glob("*.bak.*")) == []

    def test_flag_and_env_routes_give_identical_output(self, tmp_path):
        """Sin flag el comportamiento no cambia: ruta ENV y ruta flag, misma salida."""
        _make_project(tmp_path / "a", _legacy_1_0_config())
        _make_project(tmp_path / "b", _legacy_1_0_config())
        via_env = _run_cli(["--migrate", "--dry-run"], env_root=tmp_path / "a")
        via_flag = _run_cli(
            ["--migrate", "--dry-run", "--project-root", str(tmp_path / "b")],
            env_root=None,
        )
        assert via_env.returncode == via_flag.returncode == 0
        assert via_env.stdout == via_flag.stdout

    def test_nonexistent_project_root_fails_closed_without_touching_anything(
        self, tmp_path
    ):
        """Raiz inexistente: rc 1 con mensaje, nada creado bajo esa ruta."""
        missing = tmp_path / "no_existe"
        result = _run_cli(["--migrate", "--project-root", str(missing)], env_root=None)
        assert result.returncode == 1
        assert "project root" in result.stderr.lower()
        assert not missing.exists()

    def test_root_without_agents_json_does_not_create_one(self, tmp_path):
        """Raiz valida sin .agent/config/agents.json: error, y no se crea el fichero."""
        (tmp_path / "vacio").mkdir()
        result = _run_cli(
            ["--migrate", "--project-root", str(tmp_path / "vacio")], env_root=None
        )
        assert result.returncode != 0
        assert not (tmp_path / "vacio" / ".agent").exists()
