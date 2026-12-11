Retoma una sesión pausada de forma segura.

1. Ejecuta `python .agent/agent_controller.py --recover --project-root <workspace>` (sustituye `<workspace>` por el workspace activo: `AGENT_PROJECT_ROOT` o el destino del vuelo).
2. Ejecuta `python .agent/agent_controller.py --project-root <workspace>`.
3. Lee `TURN.md`, `work_plan.md`, `execution_log.md` y `STATE.md` si existe.
4. Resume en 3-5 líneas el estado actual y el siguiente paso recomendado.
5. Continúa solo si el turno coincide con tu rol; si no, informa al usuario.
