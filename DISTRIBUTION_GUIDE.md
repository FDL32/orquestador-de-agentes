# Distribution Guide

## Purpose

This template is meant to be copied into a new project and used locally.

## Version contract

- `pyproject.toml` = portable package version
- `.agent/.version_manifest.json` = core/system version
- Both versions must stay documented together

## Canonical commands

```powershell
python scripts/detect_version.py .
```

## Legacy aliases

```powershell
python scripts/detect_agent_system_version.py .
```

The copy-upgrade chain is retired; see `UPGRADE_GUIDE.md`.

## Distribution checklist

- Copy the portable folder completely.
- Remove runtime state, caches and logs before shipping.
- Verify the version contract.
- Run the safe test wrapper in the target project.
