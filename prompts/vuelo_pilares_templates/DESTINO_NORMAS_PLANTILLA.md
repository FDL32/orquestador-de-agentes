<!-- Marcadores declarados: <PROYECTO> <SIGLAS> <FECHA> <SHA_PARTE_1> <SHA_PARTE_2> <SHA_PARTE_3> <RUTA_PROPIA> <ORDEN_PRUEBAS> <CANDADO_SUITE_MOTOR> <ROSTER_MOTOR> <MOTOR_ROOT> <CUPO_MEDIDO> <COPIA_SEGURIDAD> <NORMAS_PROPIAS> -->

# Normas vigentes del equipo {{SIGLAS}} ({{PROYECTO}})

Hechas el {{FECHA}} con las tres partes: índice del motor {{SHA_PARTE_1}}, destinos {{SHA_PARTE_2}}, este destino {{SHA_PARTE_3}} (12 primeros caracteres del sha256 de cada fichero). Si alguna huella ha cambiado, se rehacen antes de seguir.

**Este fichero es el único que vale**, en `{{RUTA_PROPIA}}`. No se trabaja con copias. Su huella se apunta en el diario al leerlo; en cada latido y antes de abrir una sesión se vuelve a calcular y, si ha cambiado, se relee entero. Tras compactar o cambiar de papel se relee siempre, y también el diario (P27).

**Quién manda:** una orden del usuario más reciente; luego la sección 3; luego la 2; luego el motor. Si dos reglas chocan y esto no lo resuelve, se para y se pregunta.

## 1. Suelo

Copia aquí, resuelta, la sección 1 de `vuelo_pilares_destinos.md`: cada línea dice qué hay que hacer y, entre paréntesis, su pilar. Solo la cambia una orden del usuario que la nombre.

## 2. Todos los destinos

Copia aquí, resueltas, las filas de la sección 2 de `vuelo_pilares_destinos.md`, y las secciones 3 y 4 enteras, con estos datos:

- Nombres: `CO-{{SIGLAS}}-n`, `IM-{{SIGLAS}}-n`, `TR-{{SIGLAS}}-n`.
- Pruebas completas: `{{ORDEN_PRUEBAS}}`. Antes se mira `{{CANDADO_SUITE_MOTOR}}`: si está, corre la suite del motor y se espera.
- A quién se consulta en el motor: `active_roles.supervisor` en `{{ROSTER_MOTOR}}`; si no hay, se apunta y va al usuario.
- Panel de modelos: `asignaciones` en `{{MOTOR_ROOT}}/.agent/config/agents.json`.
- Tabla de modelos de los destinos: `modelos_en_destinos`, en ese mismo fichero. Se cita, no se copia: puede cambiar. A la coordinadora no se le aplica (P31).
- Copia de seguridad: `{{COPIA_SEGURIDAD}}`. Si no se puede hacer, se para.
- Cupo medido: `{{CUPO_MEDIDO}}`. Se lee, no se escribe; si tiene más de una hora, se pregunta a la supervisora del motor.

## 3. Solo {{PROYECTO}}

{{NORMAS_PROPIAS}}

Si una de estas toca un pilar, lo nombra y cita la orden del usuario que la respalda.

## Se hereda del motor

Lo que no se nombra aquí.

Comprobación antes de darlas por buenas: una lente lee este fichero contra las tres partes y contesta si alguna línea afloja el suelo, si falta alguna fila y si algo no lleva su orden.
