# Debug y registro de errores

> Rescatado de `.claude/rules/00-startup.md` (WOT-2026-284a): agnostico, visible a cualquier
> backend (antes solo Claude Code lo veia).

- Scripts de un solo uso o depuracion deben ir a `tests/sandbox/debug_*.py`. Nunca en la raiz.
- Registra errores persistentes en `PROJECT.md` (sin datos sensibles; usa `***REDACTED***`).
