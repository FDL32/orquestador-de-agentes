# DEC-047T-001: arranque sin cifras volátiles como premisa

**Ticket:** WOT-2026-047t
**Fecha:** 2026-12-10
**Estado:** DECIDED
**Autor:** Decisión de proceso del ticket WOT-2026-047t

## Contexto

El prompt de arranque tenía reglas puntuales para tratar SHA desfasados y para
releer `last-run.json` antes de un push, pero no una regla única que cubriera
todo el artefacto de arranque. Una cifra de estado que viaja como premisa puede
caducar antes de que la sesión la mida, aunque el texto siga siendo coherente.

## Decisión

(i) Un prompt de arranque ordena la MEDICIÓN fresca desde `last-run.json` y el
PREFLIGHT; no cita cifras de estado volátil como premisa.

(ii) Si cita una cifra para contexto, debe etiquetarla `snapshot fechado
<fecha>` y declarar explícitamente que NO es una premisa.

(iii) Las reglas existentes de las líneas 289-290 (los SHA están
«DESFASADOS por definicion» y manda el PREFLIGHT) y 326-329 (releer
`last-run.json` «FRESCO» antes de un push) se conservan sin eliminarse ni
debilitarse. Esta decisión es aditiva.

## Non-goals

(iv) Esta decisión no tiene los siguientes objetivos:

- No se automatiza la generación del prompt de arranque.
- No se prohíbe la evidencia fechada; solo se prohíbe usarla como premisa sin
  la etiqueta `snapshot fechado <fecha>` y la declaración de no-premisa.
- No se toca `AGENTS.md`, `CLAUDE.md`, `.claude/rules/00-startup.md`,
  `prompts/orchestrator_session_bootstrap_design.md` ni
  `prompts/backlog_triage.md`.

## Consecuencias

El texto normativo queda en la sección de arranque de
`prompts/orchestrator_session_bootstrap.md` y remite a esta DEC y a
`AGENTS.md:282` para el criterio de evidencia fechada. Las reglas específicas
de preflight y push siguen siendo aplicables además de esta regla general.

## Reversibilidad

Alta. La regla es documental y puede revertirse eliminando la frase normativa
y esta DEC, sin cambiar código ni automatizaciones.
