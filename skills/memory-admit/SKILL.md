---
name: memory-admit
version: 1.0.0
description: Recuerda el procedimiento de alta de memoria antes de escribir en la memoria privada o en la portable. Usar cuando se va a guardar un aprendizaje o el aviso de escritura en memoria lo pide. No usar para consolidar la memoria ya escrita (ver memory-consolidate) ni para generar observaciones al cierre (ver session-close-observations).
triggers: [/memory-admit, memory-admit]
author: agent
role: shared
stage: memory
writes_memory: false
quality_gate: false
tags: [memory, admission]
---

# memory-admit

Usa esta skill cuando vayas a guardar un aprendizaje en memoria privada o
portable, o cuando el aviso preventivo de escritura lo pida.

Lee entero `prompts/memory_upload.md` del `repo_motor` antes de actuar. Ese
prompt describe el procedimiento canonico de alta y sus comprobaciones.

Esta skill solo apunta al procedimiento; no consolida memoria ya escrita ni
genera observaciones de cierre. Si esta skill y el prompt divergen, manda el
prompt.

Aplica la version del prompt que corresponda al repo_motor activo.
