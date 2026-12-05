---
name: suite-optimization
version: 1.0.0
description: Juez que lee la evidencia de run_history.jsonl y propone, o aplica, UN piloto de optimizacion de la suite del motor sin relajar asserts ni tocar barreras git reales (salvo una mejora de fixture demostrablemente segura), distinguiendo coste eliminable de coste re-atribuido. Usar cuando la suite canonica es lenta y hay una corrida completa en run_history.jsonl de la que derivar el objetivo. No usar para auditar la calidad de los tests (ver test-audit), para activar xdist ni para optimizar a ciegas desde la atribucion de pytest.
triggers: [/suite-optimization, suite-optimization, optimizar-suite]
author: agent
role: manager
stage: implement
writes_memory: false
quality_gate: false
tags: [core, system, tests, performance, codeonly]
source_prompt: prompts/suite_optimization.md
contract_id: cid-suite-optimization-v1
---

# suite-optimization

Skill para optimizar la suite de tests del motor **basandose en evidencia**, no
en intuicion ni en la atribucion enganosa de pytest. Lee la telemetria que
`run_pytest_safe` acumula (WOT-2026-021w: `run_history.jsonl`, alimentado por el
`--durations=25` de WOT-2026-021t), clasifica los lentos por CAUSA probable y
propone UN piloto con disciplina CEM.

NO reimplementa el metodo: el flujo completo vive en
`prompts/suite_optimization.md`.
**El prompt es la fuente de verdad; si algo diverge, prevalece el prompt.**

## Cuando usarla

- Hay evidencia acumulada en `run_history.jsonl` de corridas `--level all` y se
  quiere reducir el wall-clock de la suite SIN degradar cobertura ni barreras.
- Como insumo previo a decidir si vale la pena xdist-all (WOT-2026-020p).

## Cuando NO usarla

- Para activar xdist `--level all` (esa es la familia 020p, sesion dedicada).
- Para tocar el sandbox/hermeticidad de tests (familia 021k/020p): requiere su
  propia sesion con diseno.
- Para "ir mas rapido" relajando asserts o mockeando git plumbing real: eso NO es
  optimizacion, es romper barreras.

## Trampas verificadas

Consulta la seccion correspondiente de `prompts/suite_optimization.md`; sus
trampas verificadas, guard y condiciones son normativos alli.

## Prompt canonico

Leer y aplicar `prompts/suite_optimization.md`. Hereda filosofia CEM de
`prompts/audit_agent_output.md` y consigna adversarial de
`prompts/manager_review.md`.

Las condiciones de aplicacion y la restriccion de un unico piloto se gobiernan
exclusivamente en `prompts/suite_optimization.md`.
