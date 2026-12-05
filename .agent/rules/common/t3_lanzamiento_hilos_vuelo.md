# T3: lanzamiento de hilos de vuelo (referencia bajo demanda)

## Procedimiento

Para un hilo de vuelo con worktree propio, no uses
`workspaceStrategy: worktree`. Crea primero el worktree desde `repo_motor`,
sobre un SHA base explicito:

    git worktree add -b <rama> <ruta> <sha-base>

Lanza despues el hilo con `workspaceStrategy: existing_worktree`, indicando la
ruta y la rama ya creadas.

Declara siempre la seleccion como `modelSelection: {instanceId, model}`. No
pases proveedor o modelo como parametros sueltos. Tras el lanzamiento,
confirma la seleccion efectiva con `t3_thread_configuration`.

Comprueba tambien con `t3_thread_read` que `worktreePath` no sea nulo y que el
estado sea distinto de `failed`.

Si el lanzamiento falla, deja asentado el hilo failed, conserva la evidencia y usa
el siguiente codigo de sesion; no reutilices el codigo ni reintentes sobre ese
hilo. Da de alta cada hilo en el registry con `registry_ops.py alta --apply`
y `--roster` antes de continuar el vuelo.

## Alta y asiento de IM y TR

El alta de un IM o un TR exige `--lentes-previstas` con una lista JSON de al
menos dos lentes distintas en forma `backend|modelo`; una tarea sin lentes se
lanza como subagente por `delegate_task` y no se da de alta en el registry.

    registry_ops.py alta --code <CODE> --role implantacion --slot <SLOT> --thread-id <THREAD> --started <ISO> --status ACTIVA --ticket <WOT-YYYY-NNNx> --celda-de im --orden-message-id <UUID> --motivo <TEXTO> --lentes-previstas '["antigravity|gemini-3.8-flash-high","opencode|nan/gemma4"]' --by <QUIEN> --reason <MOTIVO> --registry <REGISTRY> --roster <ROSTER> --apply

El asiento a `ASENTADA` exige `--lentes` con cada veredicto en forma canonica
(`lente`, `veredicto` y `fuente`), nunca otra clave de identidad:

    registry_ops.py asiento --code <CODE> --status ASENTADA --lentes '[{"lente": "antigravity|gemini-3.8-flash-high", "veredicto": "APPROVE", "fuente": "ruta/al/veredicto.md"}, {"lente": "opencode|nan/gemma4", "veredicto": "APPROVE", "fuente": "ruta/al/veredicto2.md"}]' --by <QUIEN> --reason <MOTIVO> --registry <REGISTRY> --roster <ROSTER> --apply

El detalle (formas invalidas, dos lentes distintas, fecha de corte) vive en los mensajes de rc 2 de `registry_ops.py`; esta regla no los redeclara.
