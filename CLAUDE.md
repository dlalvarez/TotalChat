# CLAUDE.md — Reglas para agentes de código en TotalChat

Este archivo se carga en cada sesión de Claude Code. Complementa a `AGENTS.md`
(gobierno SDD) y prevalece sobre él solo en lo que se indica aquí. El origen de
estas reglas es la auditoría del 2026-12-06 y la desviación aceptada
`DEV-001` en `docs/ACCEPTED_DEVIATIONS.md`.

## Rama y PRs

- Rama de integración: `develop-Claude`. Nunca hagas push directo a `main` ni a `develop`.
- Un PR por tarea del plan de auditoría. Ramas `claude/<NN>-<slug>`.
- Si un PR depende de otro, apílalo sobre la rama del anterior y dilo en la descripción.
- Antes de cada commit: `python scripts/check_sdd_scope.py` y `cd backend && pytest`.

## Capa conversacional (`backend/app/ai/`)

Principio: **el LLM conversa, las tools deciden, PostgreSQL recuerda.**

1. El prompt de sistema del asesor no supera ~250 palabras. **Prohibido agregar
   instrucciones al prompt para corregir un caso puntual.** Un caso nuevo se agrega
   primero al set de evaluación; si falla, se corrige la tool o el estado.
2. El estado de la reserva (la "ficha") solo lo escriben las tools de escritura,
   que validan contra la base de datos. El LLM nunca escribe estado devolviendo JSON.
3. No se filtran ni reescriben respuestas del modelo con regex ni plantillas fijas.
   Se permite únicamente un filtro de fuga de datos internos (UUID, nombres de schema).
4. Las tools devuelven hechos, nunca instrucciones de redacción.
5. Ningún fallo del proveedor LLM ni del parseo es silencioso: se registra con tipo de
   error y contexto técnico mínimo, **sin** contenido del usuario ni secretos.
6. Las garantías de negocio (no reservar sin servicio, no confirmar sin pago, etc.)
   viven en el orden y la validación de las tools, no en el texto del prompt.

## Base de datos

- PostgreSQL es la fuente de verdad. Integridad en la BD (constraints) antes que en código.
- Todo cambio de schema de tenant va en `backend/app/tenancy/schema.py` como migración
  idempotente versionada en `tenant_schema_migrations`.
- Cualquier DDL que tome locks fuertes (`ACCESS EXCLUSIVE`), reescriba tablas o pueda
  fallar con datos existentes debe documentar en el PR: lock, duración esperada,
  consulta de verificación previa y plan de rollback.
- `CREATE INDEX CONCURRENTLY` no puede ir dentro de una transacción.

## Seguridad y privacidad

- Nunca registres el texto de mensajes de pacientes, tokens, API keys ni payloads completos.
- Nada de secretos en el repo ni en la URL; usa variables de entorno o credenciales de systemd.
- Preferir componentes self-hosted u open source cuando sean viables.

## Tests

- Tests unitarios con SQLite y proveedor LLM simulado: rápidos, en CI siempre.
- Tests de integración con PostgreSQL: marcados `@pytest.mark.postgres`.
- Evaluación conversacional contra el modelo real: marcados `@pytest.mark.llm`,
  fuera del CI normal; verifican la ficha final, no el texto exacto.
