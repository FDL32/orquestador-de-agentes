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

Antes de lanzar, ejecuta el paso 1, sin hilo: comprueba el encargo y pega el
mensaje inicial que imprime `preflight_brief.py` al lanzar el hilo.

    python scripts/flight/preflight_brief.py --rol <ROL> --brief <ENCARGO> --documento <FICHA> --ticket <WOT-AAAA-NNNx> --reporta-a <CO>

Con el hilo ya creado, ejecuta el paso 2: repite la comprobacion y deja el recibo en `<RECIBO>`.

    python scripts/flight/preflight_brief.py --rol <ROL> --brief <ENCARGO> --documento <FICHA> --ticket <WOT-AAAA-NNNx> --reporta-a <CO> --thread-id <THREAD> --out <RECIBO>

Despues, el alta, con ese recibo y los mismos encargo y ficha:

    registry_ops.py alta --code <CODE> --role implantacion --slot <SLOT> --thread-id <THREAD> --started <ISO> --status ACTIVA --ticket <WOT-YYYY-NNNx> --reporta-a <CO> --brief <ENCARGO> --documento <FICHA> --recibo-preflight <RECIBO> --celda-de im --orden-message-id <UUID> --motivo <TEXTO> --lentes-previstas '["<primera elegible>","<segunda elegible>"]' --by <QUIEN> --reason <MOTIVO> --registry <REGISTRY> --roster <ROSTER> --apply

Para un TR, el ticket es opcional. Si el generador o el preflight fallan, puede
usarse la renuncia explicita `--recibo-preflight-waiver "<motivo>"`; los
mensajes de rc 2 dicen que falla y con que orden se arregla, y `RECIBO_CUTOFF`,
en `registry_ops.py`, desde cuando se exige.

Los marcadores de primera y segunda elegible salen de `asignaciones.lentes_p34.papeles`: la
primera, de `lector`; la segunda, de `verificador` de su celda, sin las que excluye la
independencia (P33). No son nombres literales de modelo.

El asiento a `ASENTADA` exige `--lentes` con cada veredicto en forma canonica
(`lente`, `veredicto` y `fuente`), nunca otra clave de identidad:

    registry_ops.py asiento --code <CODE> --status ASENTADA --lentes '[{"lente": "<primera elegible>", "veredicto": "APPROVE", "fuente": "ruta/al/veredicto.md"}, {"lente": "<segunda elegible>", "veredicto": "APPROVE", "fuente": "ruta/al/veredicto2.md"}]' --by <QUIEN> --reason <MOTIVO> --registry <REGISTRY> --roster <ROSTER> --apply

El detalle (formas invalidas, dos lentes distintas, fecha de corte) vive en los mensajes de rc 2 de `registry_ops.py`; esta regla no los redeclara.

Lo que cambia de una sesion sin cambiar su estado se anota con el mismo programa, nunca
editando el fichero. Sin `--append` sustituye la nota anterior:

    registry_ops.py nota --code <CODE> --nota <TEXTO> --append --by <QUIEN> --reason <MOTIVO> --registry <REGISTRY> --roster <ROSTER> --apply

<!-- ACTIVIDAD: A-10 | brief IM desde el borrador de un TR | TIPIFICADA | dueno=aqui | programa=scripts/flight/gen_brief_roles.py brief-im,scripts/flight/gen_brief_roles.py brief-tr | control=ninguno | deuda=ninguna -->
## Documentos de lanzamiento

Estos documentos los escribe `scripts/flight/gen_brief_roles.py`, no una persona; sus opciones se consultan con `--help`.

| tipo | para que sirve | quien lo recibe |
|---|---|---|
| `brief-im` | el IM implanta un ticket | IM |
| `brief-tr` | el TR tria o audita y entrega ficha | TR |
| `encargo-builder` | quien escribe hace el cambio de un IM o la ficha de un TR; con mas de 12 criterios, las pruebas van en encargos aparte (`--parte`) | Builder (IM) o escritor (TR) |
| `encargo-revisor` | quien revisa mira la entrega de quien escribe | Revisor de la celda, IM o TR |
| `encargo-lentes` | una lente lee el commit o la ficha y da veredicto en su carpeta; uno por lente (`--lente`) | Lentes |
| `arranque` | la coordinadora entrante toma el mando | Coordinadora |

Antes de lanzar se pasa `--comprobar` sobre el documento (rc 0); el ARRANQUE lo valida ademas el rotador.

Una auditoria es un brief de TR con `--auditoria`: se indica la carpeta de la auditoria anterior o la palabra `ninguna`; la ruta de entrega tiene que ser una carpeta que ya exista dentro del vuelo.

El alta de un TR es la orden de «Alta y asiento de IM y TR» con `--role triaje` y `--celda-de tr`.
