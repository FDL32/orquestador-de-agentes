# MIGRATION_GUIDE.md - Guía de Migración a Modelo con Manifests

## Propósito y Alcance

Esta guía proporciona instrucciones operativas para migrar proyectos legacy al modelo de manifests multiagente. El modelo introduce `project_manifest.toml` como contrato estable y `.version_manifest.json` como estado técnico, reemplazando la detección por markers legacy.

**Alcance:**
- Proyectos existentes sin manifests.
- Proyectos con manifests parciales.
- No cubre instalación inicial ni proyectos ya canónicos.

**Consistencia:**
- Alineada con `.agent/rules/common/project_manifest_architecture.md`.
- Compatible con `agent_system/docs/MANIFEST_SPEC.md`.

## Definición de Proyecto Legacy

Un proyecto legacy es aquel que no usa manifests como autoridad primaria:

- **Sin `project_manifest.toml`**: Proyecto sin contrato establecido. Relies en detección heurística de rutas y configuración.
- **Con solo `.version_manifest.json`**: Tiene estado técnico pero falta contrato. Puede estar en drift si rutas cambiaron.
- **Con solo markers legacy**: Archivos indicadores (e.g., `.agent/agent_controller.py`, hooks/) sin manifests. Requiere migración completa.

Proyectos legacy operan con markers legacy como fallback, pero no son compatibles con el modelo completo de autoridad.

## Flujo Operativo de Migración

Sigue un proceso de 4 pasos para migrar de forma segura:

1. **Detect**: Identificar estado actual del proyecto usando herramientas de diagnóstico.
2. **Assess**: Evaluar compatibilidad, drift y acciones necesarias.
3. **Repair**: Aplicar cambios para establecer manifests y corregir inconsistencias.
4. **Validate**: Verificar que la migración sea exitosa y el proyecto opere correctamente.

El flujo es iterativo; regresa a detect si surgen problemas.

## Comportamiento de Herramientas

### `doctor_agent_system.py`
- **Propósito**: Diagnóstico no invasivo del estado del sistema.
- **Acciones**: Lee estado actual, valida consistencia, reporta problemas sin modificar archivos.
- **Salida**: Reporte con recomendaciones para migración.
- **Uso**: Primer paso en detect/assess.

### `doctor_agent_system.py --repair-manifest`
- **Propósito**: Crear manifests básicos desde markers legacy.
- **Acciones**: Genera `project_manifest.toml` y `.version_manifest.json` basados en estructura detectada. Actualiza status a "recovered", confidence a "recovered_from_markers".
- **Limitaciones**: No mueve archivos ni cambia estructura. No destructivo.
- **Uso**: Paso repair para proyectos sin manifests.

### `migrate_legacy_project.py --auto`
- **Propósito**: Migración automática no destructiva.
- **Acciones**: Diagnóstica, reporta, genera manifests base si faltan. No mueve archivos, no consolida carpetas, no cambia estructura.
- **Limitaciones**: Solo acciones seguras; requiere --confirm para cambios estructurales.
- **Uso**: Automatización de detect/assess/repair básica.

### `migrate_legacy_project.py --confirm`
- **Propósito**: Migración completa con cambios estructurales.
- **Acciones**: Ejecuta consolidación de `.agent/`, movimiento de archivos, corrección de rutas en drift, upgrade de schema.
- **Requisitos**: Usuario confirma acciones destructivas.
- **Uso**: Paso final para migraciones completas.

## Regla Explícita: --auto vs --confirm

- **`--auto`**: Modo diagnóstico y repair básico. Solo diagnostica, reporta problemas, genera manifests base no destructivos. No realiza cambios estructurales, movimientos de archivos o consolidaciones. Seguro para ejecutar automáticamente.
- **`--confirm`**: Modo de cambios reales. Obligatorio para acciones destructivas como mover carpetas, cambiar rutas, consolidar `.agent/`, o upgrades que modifiquen estructura. Requiere confirmación explícita del usuario.

## Casos de Error y Resolución

### Múltiples `.agent/`
- **Síntoma**: Más de una carpeta `.agent/` en el proyecto.
- **Causa**: Migraciones parciales o conflictos de versiones.
- **Resolución**: `migrate_legacy_project.py --auto` reporta conflicto. Requiere `--confirm` para consolidar en una sola carpeta canónica.

### Rutas en Drift
- **Síntoma**: Rutas detectadas no coinciden con manifests existentes.
- **Causa**: Cambios manuales post-manifest.
- **Resolución**: `doctor_agent_system.py` informa del drift de `paths.root` y `paths.agent_dir`; `migrate_legacy_project.py --confirm` corrige en `project_manifest.toml` el que es reparable; el ambiguo se resuelve a mano.

### `project_manifest.toml` Presente pero `.version_manifest.json` Ausente
- **Síntoma**: Contrato existe pero falta estado técnico.
- **Causa**: Proyecto parcialmente inicializado.
- **Resolución**: `doctor_agent_system.py --repair-manifest` genera `.version_manifest.json` con status "recovered", confidence "recovered_from_markers".

### `.version_manifest.json` Presente pero Contrato Ausente
- **Síntoma**: Estado técnico existe pero falta contrato.
- **Causa**: Upgrade incompleto o migración parcial.
- **Resolución**: `migrate_legacy_project.py --auto` genera `project_manifest.toml` desde estado existente y markers.

## Significado de Estados

### Status (en .version_manifest.json)
- **canonical**: Instalación estándar, sin modificaciones manuales. Alta confianza.
- **recovered**: Proyecto reparado desde markers legacy. Requiere verificación.
- **unknown**: Estado no determinado. Requiere diagnóstico.

### Confidence (en .version_manifest.json)
- **high**: Información validada, origen confiable.
- **medium**: Información parcialmente validada.
- **low**: Información limitada, posible inconsistencia.
- **recovered_from_markers**: Origen no-canónico, generado desde estructura detectada.

## Ejemplos de Migración Paso a Paso

### Ejemplo 1: Proyecto Legacy Sin Manifests

1. **Detect**: `doctor_agent_system.py` reporta "Proyecto legacy: sin manifests, markers detectados".
2. **Assess**: `migrate_legacy_project.py --auto` confirma estructura válida, recomienda generar manifests.
3. **Repair**: `doctor_agent_system.py --repair-manifest` crea `project_manifest.toml` y `.version_manifest.json` con status "recovered", confidence "recovered_from_markers".
4. **Validate**: `doctor_agent_system.py` confirma manifests presentes, sin drift.

### Ejemplo 2: Proyecto con Drift de Rutas

1. **Detect**: `doctor_agent_system.py` informa de "paths.agent_dir drift: declared '<ruta>' but expected '.agent'".
2. **Assess**: Evaluar si drift es intencional o error.
3. **Repair**: `migrate_legacy_project.py --confirm` corrige `paths.agent_dir` en `project_manifest.toml`; si la carpeta declarada también existe, es ambiguo y se resuelve a mano.
4. **Validate**: Verificar que rutas coincidan y herramientas operen correctamente.

### Ejemplo 3: Múltiples `.agent/`

1. **Detect**: `migrate_legacy_project.py --auto` reporta "Múltiples .agent/ detectadas".
2. **Assess**: Usuario decide cuál es canónica.
3. **Repair**: `migrate_legacy_project.py --confirm` consolida en una carpeta, actualiza manifests.
4. **Validate**: Confirmar una sola `.agent/`, manifests actualizados.

## Checklist Final de Validación Post-Migración

- [ ] `project_manifest.toml` presente y válido según `MANIFEST_SPEC.md`.
- [ ] `.version_manifest.json` presente con status apropiado (canonical o recovered).
- [ ] Rutas en manifests coinciden con estructura real del proyecto.
- [ ] No múltiples `.agent/` ni carpetas legacy.
- [ ] `doctor_agent_system.py` reporta estado válido sin errores críticos (acepta "Proyecto canónico" o "Proyecto recovered" según caso).
- [ ] `doctor_agent_system.py` no reporta drift crítico.
- [ ] Herramientas operan correctamente (orquestador, agent_controller).
- [ ] Logs de seguridad limpios (sin WRITE_BLOCKED o BASH_BLOCKED).
- [ ] Tests pasan si aplicable (`run_pytest_safe.py`).

Si el checklist falla, regresar a detect y repetir flujo.
