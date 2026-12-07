# Accepted Deviations

This file records approved deviations from TotalChat governance, roadmap, architecture, or specs.


## Recording format

When a deviation is approved, add an entry with:

- Date
- Related issue/PR
- Governing document or spec affected
- Approved deviation
- Reason
- Scope and implementation limits

## DEV-001 — Reescritura de la capa conversacional según auditoría

- **Fecha:** 2026-12-06
- **Issue/PR relacionado:** PR "CLAUDE.md y desviación DEV-001" contra `develop-Claude`, y los PRs del plan de auditoría que le siguen.
- **Documentos afectados:** `docs/CONVERSATION_ORCHESTRATION.md`, `docs/AI_BOUNDARIES.md`, `specs/005-langgraph-agent/`, secuencia 8A.x de `docs/ROADMAP.md` (Fase 8).
- **Desviación aprobada:** reemplazar el patrón intérprete JSON + respuesta + guardas regex/plantillas por un único agente con tool-calling, cuyas tools de escritura validan contra PostgreSQL y mantienen la ficha de la reserva. No se usa LangGraph en esta etapa.
- **Motivo:** la auditoría del 2026-12-06 mostró que el estado conversacional falla en silencio cuando el intérprete no devuelve JSON válido y que las guardas reemplazan la respuesta del modelo con plantillas fijas, lo que impide conversar libremente con memoria fiable.
- **Alcance y límites:** aplica a `backend/app/ai/` y a su cableado en `backend/app/channels/` y `backend/app/api/telegram.py`. No cambia el dominio de reservas, pagos ni multitenancy, salvo los ajustes de integridad y concurrencia listados en el plan. El LLM sigue sin ser fuente de verdad. Aprobado por el propietario del repositorio (Diego Alvarez).

