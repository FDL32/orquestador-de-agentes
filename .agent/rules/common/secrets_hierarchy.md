# Jerarquia de secretos

> Movido desde `.claude/rules/01-security-architecture.md` (WOT-2026-284a): contenido
> agnostico, visible a cualquier backend. Las prohibiciones duras (no hardcodear tokens, no
> tocar `privada/`) ya viven siempre-cargadas en AGENTS.md seccion "Secretos y seguridad";
> este modulo es el detalle bajo demanda.

**Nota de alcance:** `privada/` es un **fallback operativo local**, no la solución
de seguridad final. La jerarquía canónica por contexto es:

- **Local mono-usuario:** keyring / OS DPAPI.
- **Compartido o versionado cifrado:** SOPS + age.
- **Productivo / backend:** OAuth2 / OIDC / token efímero.
- **`privada/`** solo aplica como separación por convención (fuera del workspace del
  agente + `.gitignore` + hook `guard_paths`) cuando ninguna de las opciones
  anteriores es viable todavía; NO es una barrera criptográfica.

1. **`privada/`**: FUERA del workspace del agente. Contiene `.env` y configuración
   sensible como fallback operativo mientras no exista una alternativa de la
   jerarquía anterior. NUNCA leer ni escribir aquí.
2. **Workspace del agente**: usa `.env.example` con variables vacías; nunca un
   `.env` real.
3. **Carga de secretos**: siempre vía variables de entorno desde `privada/` u otro
   mecanismo de la jerarquía anterior, nunca hardcodeadas en código del repo.
- **PROHIBIDO** hardcodear tokens/passwords. Usar siempre variables de entorno y
  `***REDACTED***` en logs.
