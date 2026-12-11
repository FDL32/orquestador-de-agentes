Ejecuta el siguiente comando y muestra el resultado interpretado (sustituye `<workspace>` por el workspace activo: `AGENT_PROJECT_ROOT` o el destino del vuelo):

```bash
python .agent/agent_controller.py --project-root <workspace>
```

Si el comando falla, muestra el turno actual desde `collaboration/TURN.md`, las fases de `collaboration/work_plan.md` (completadas / pendientes) y las notificaciones pendientes de `collaboration/notifications.md`.

Indica claramente quién tiene el turno (Manager o Builder), qué fase está activa y cuál es el siguiente paso recomendado.
