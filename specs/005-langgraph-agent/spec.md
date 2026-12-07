> **Reemplazada (2026-12-06, DEV-001).** Esta spec describe un agente basado en LangGraph que no se implementó. La arquitectura vigente está en `docs/CONVERSATION_ORCHESTRATION.md`.

# Spec 005 — LangGraph Booking Agent

## Objetivo

Crear agente conversacional para reservas.

## Alcance

- LLMProvider.
- OpenAICompatibleProvider configurable mediante factories internas.
- EmbeddingsProvider.
- LangGraph.
- Tools.
- Estado conversacional.
- Búsqueda semántica.
- Conversaciones simuladas.

## Reglas

- IA no inventa precios.
- IA no inventa disponibilidad.
- IA no confirma pagos.
- Tools ejecutan dominio.
