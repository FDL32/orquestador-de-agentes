---
paths:
  - ".claude/**"
  - ".env*"
  - "privada/**"
  - ".agent/hooks/**"
  - "scripts/pip_audit_project.py"
---
# Arquitectura de Seguridad y Controles Automáticos

> Reglas operativas básicas (no tocar `privada/`, no commitear secretos, no desactivar `guard_paths`): ver [AGENTS.md sección "Secretos y seguridad"](../../AGENTS.md#secretos-y-seguridad). Este archivo añade detalles técnicos específicos de Claude Code (hooks, pip-audit, allowlist).

## Política de Secretos

Jerarquia completa (privada/ como fallback, keyring/DPAPI -> SOPS+age -> OAuth2, reglas de .env
y la prohibicion de hardcodear tokens): `.agent/rules/common/security_hierarchy.md`. Las
prohibiciones duras ya estan siempre-cargadas en AGENTS.md seccion "Secretos y seguridad".

## Controles Activos
### Hook `guard_paths` (Claude Code)
Lo lanza `.agent/hooks/claude_guard_entry.py`, registrado en `.claude/settings.json` como `PreToolUse` de `Write|Edit|MultiEdit`. Solo ve esas herramientas: no ve `Bash` ni las lecturas. En ellas bloquea:
- `privada/`, archivos `.env` y las demás rutas de `PROTECTED_PATH_PATTERNS` y `PROTECTED_FILENAMES` (`.agent/hooks/guard_paths.py`)
- rutas fuera de los repos autorizados

NO protege `.agent/collaboration/TURN.md`: ningún patrón lo cubre. No editarlo a mano es una norma sin cablear.

- Si el hook bloquea, informa al usuario y detente.

### `pip-audit` (Supply Chain)
Ejecuta `python scripts/pip_audit_project.py` localmente (pre-push) para detectar CVEs en dependencias del proyecto. No se aceptan vulnerabilidades sin mitigación explícita o documentación en `PROJECT.md`.

### State Drift Detection
`agent_controller.py --validate` previene estados imposibles entre `work_plan.md` y `execution_log.md` (e.g. plan en IN_PLANNING pero log en READY_FOR_REVIEW). Corrige el log activo si se detecta un drift.

### Allowlist de Lectura Remota
Si operas como agente remoto, limita la lectura a: `scripts/`, `bus/`, `runtime/`, `tests/unit/`, `pyproject.toml`, `.md` de raíz, y `agent_system/docs/reference/`.
