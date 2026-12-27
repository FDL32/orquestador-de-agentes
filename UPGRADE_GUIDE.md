# RETIRADA DEL UPGRADE POR COPIA

This is a retirement note for WOT-2026-249b.

The copy-upgrade chain has been retired: `scripts/upgrade.py`,
`scripts/upgrade_agent_system.py`, `scripts/rollback.py`, and
`scripts/cleanup_legacy.py` are no longer part of the motor. The motor is no
longer copied into a destination project. It lives in one place and is linked
with `python scripts/install_agent_system.py` using `--install` or `--sync`.
It has not been measured that this migrates a v9.2 project by itself; this note
makes no migration promise.

Existing copies in `.agent/backups/backup_*` are not touched. Restoring one is
a manual operation.

The version that still included the retired scripts is available from git
history. After this retirement, the following verified command displays the
old `scripts/upgrade.py`:

```powershell
git show 0344928a840033e04ded027e5a1993dc0d1d43c3:scripts/upgrade.py
```

## Version contract

- `pyproject.toml` defines the portable package version.
- `.agent/.version_manifest.json` defines the installed core version.
- The two must be kept in sync in the docs, but they are not the same value.
- `scripts/detect_version.py` remains the version detector.

## Version detection

```powershell
python scripts/detect_version.py .
```
