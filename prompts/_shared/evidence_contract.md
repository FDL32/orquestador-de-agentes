# Evidence contract (cid-evidence-contract-v0)
<!-- PROMPT-SUMMARY
what: Fuente unica del criterio "evidencia antes que relato": que cuenta como evidencia, la regla probe-o-hipotesis y las etiquetas VERIFICADO / INFERIDO / NO VERIFICADO.
when: Al redactar o auditar cualquier afirmacion causal, historica o de estado, o al citar este criterio desde otra superficie.
not: NO es una barrera de ejecucion (es una norma: ningun gancho la comprueba) ni el contrato CEM completo (prompts/audit_agent_output.md).
-->

> Fuente unica de verdad del criterio de evidencia. Adoptada en WOT-2026-044v
> (2026-10-24). Gobierno: skill apunta, prompt gobierna (AGENTS.md; X-09).
> Las demas superficies (AGENTS.md, prompts, skills) REMITEN aqui con una frase corta;
> no repiten el criterio. El test `tests/unit/test_evidence_contract_single_source.py`
> falla si una superficie distinta de este fichero lo re-declara.

---

## Norma

- **Evidencia antes que relato:** ningun auto-reporte de agente es evidencia; usa diff,
  exit code, test, evento de bus, commit o artefacto verificable.
- Toda afirmacion causal, historica o de estado va precedida de un probe ejecutado,
  o marcada como hipotesis.

## Etiquetas de hallazgo

Etiqueta cada hallazgo VERIFICADO / INFERIDO / NO VERIFICADO. Si algo es inferencia,
etiquetalo como inferencia. Solo cuentan como evidencia diff, codigo, exit code, salida
real de test, evento de bus, commit/SHA, bytes, estado git y documentacion canonica:
un output de agente es confiable solo si sus claims importantes se sostienen contra
esos artefactos reales.

## Norma sin barrera

Esta norma NO tiene barrera de ejecucion: ningun gancho comprueba, al parar, que un cierre
traiga evidencia. Cumplirla toca a quien escribe, y comprobarla a quien revisa. El gancho de
parada exigia antes un marcador en el mensaje final; se retiro en WOT-2026-591a porque solo
miraba que estuviera la palabra, no la evidencia.

## Alcance

DECISION fechada 2026-10-24: `skills/*/references/` queda DENTRO del universo escaneado
por `tests/unit/test_evidence_contract_single_source.py` (si aparece alli una
re-declaracion del criterio, el test cae) pero FUERA de reescritura, porque el censo de
WOT-2026-044v dio 0 re-declaraciones en esas rutas.

LIMITE declarado (Review 2): el test es un detector LEXICAL. Cubre las familias que
declara (auto-reporte como/no es/no vale como evidencia o prueba; informe que sustituye
la evidencia; afirmaciones causales que requieren prueba; la formula literal de la
Norma) y NO parafrasis arbitrarias: una re-declaracion en otras palabras pasa. Mismo
principio que `check_document_self_contradiction`: solo cubre los predicados que
declara.

Universo escaneado: `AGENTS.md`, `CLAUDE.md`, `prompts/`, `skills/` (incluye
`references/`) y `.agent/rules/`. Fuera de alcance: `.agent/hooks/native_stop_hook.py`,
`CONSTITUTION.md`, `.agent/rules/common/do_now_vs_defer.md`, `llms-full.txt` (derivado).
