# Orquestación conversacional

Estado: vigente desde la desviación aceptada `DEV-001` (`docs/ACCEPTED_DEVIATIONS.md`),
auditoría del 2026-12-06. Sustituye al diseño 8A.6-8A.9 (intérprete JSON, runtime con
guardas regex y respuestas fijas), que sigue disponible en el historial de git.

Principio: **el LLM conversa, las tools deciden, PostgreSQL recuerda.**

## 1. Piezas

| Pieza | Módulo | Responsabilidad |
| --- | --- | --- |
| Canal | `app/channels/telegram.py` | Resolver el tenant, guardar el mensaje (`accept`), ejecutar el turno con la conversación bloqueada (`answer`), entregar la respuesta |
| Agente | `app/ai/agent_runtime.py` | Un bucle de tool-calling por turno, con un máximo de 4 rondas |
| Prompt | `app/ai/agent_prompt.py` | Identidad configurada, tono y límites; ≤ 250 palabras |
| Ficha | `app/ai/booking_sheet.py` | Memoria de la reserva en `conversation_sessions.state` |
| Tools | `app/ai/booking_tools.py` | Únicas que escriben la ficha; validan contra el catálogo del tenant |
| Dominio | `app/services/*`, `app/ai/*_tools.py` | Catálogo, precios, disponibilidad y creación de reservas |

## 2. Un turno

1. El webhook guarda el mensaje entrante y responde 200 a Telegram.
2. En segundo plano: `SELECT … FOR UPDATE` sobre la conversación. Los turnos de un mismo
   usuario se ejecutan de uno en uno; los de usuarios distintos, en paralelo.
3. El agente arma el contexto: prompt + ficha renderizada + resumen + los últimos 20
   mensajes entregados anteriores al mensaje actual + el mensaje actual.
4. El modelo responde o llama tools. Tras cada ronda, la ficha que ve el modelo se
   actualiza con lo que escribieron las tools.
5. La ficha se guarda en todos los caminos, incluido el de error. La respuesta se envía tal
   como la escribió el modelo; solo se eliminan UUID y nombres de schema.
6. `app.channels.recover_pending` responde los mensajes que quedaron sin respuesta tras
   un reinicio (timer de systemd cada 2 min).

## 3. La ficha

Campos: servicio (con profesional, duración y modalidades), modalidad, plan con precio,
horario, paciente, reserva creada, opciones mostradas en el último turno y resumen.

- Cambiar el servicio limpia plan, horario y reserva; cambiar la modalidad limpia el horario.
- Con una reserva creada, las tools de escritura responden `reserva_ya_creada` hasta
  `reiniciar_reserva`, lo que evita reservas duplicadas.
- El modelo la ve en lenguaje natural, sin identificadores ni nombres de campos internos.
- Una sesión sin actividad durante `TOTALCHAT_SESSION_IDLE_HOURS` (24 h por defecto) se cierra
  y la siguiente empieza con la ficha vacía; solo se hereda el resumen.

## 4. Tools

| Tool | Requiere | Resultado |
| --- | --- | --- |
| `buscar_servicios` | — | Servicios reales; guarda las opciones mostradas |
| `elegir_servicio` | — | `registrado`, `ambiguo` (varios profesionales) o `no_coincide` (con sugerencias) |
| `elegir_modalidad` | servicio | `registrado` o `modalidad_no_ofrecida` |
| `consultar_precios` / `elegir_plan` | servicio | Planes y precio vigente |
| `consultar_horarios` | servicio + modalidad | Hasta 10 horarios numerados, rango ≤ 14 días, nunca en el pasado |
| `elegir_horario` | horarios mostrados | Revalida que el horario sigue libre |
| `identificar_paciente` | — | Requiere nombre y apellido |
| `confirmar_reserva` | ficha completa | Con `usuario_acepto_resumen=false` devuelve el resumen; con `true` crea la reserva `tentative` |
| `reiniciar_reserva` | — | Vacía la ficha y conserva el resumen |

Reglas de diseño:

- Las tools devuelven hechos (`resultado` + datos), nunca instrucciones de redacción.
- El orden del negocio lo imponen las tools (`falta_servicio`, `faltan_datos`), no el prompt.
- Ningún resultado contiene identificadores.
- La doble reserva la impide PostgreSQL (`ex_bookings_practitioner_no_overlap`, migración 011);
  la revalidación en las tools solo mejora el mensaje al usuario.

## 5. Garantías y dónde viven

| Garantía | Dónde |
| --- | --- |
| No inventar servicios, precios ni horarios | Las tools son la única fuente; el prompt lo pide en una línea |
| No reservar sin confirmación explícita | `confirmar_reserva` en dos pasos |
| No duplicar reservas | Bloqueo tras reservar + restricción `EXCLUDE` |
| No mezclar tenants | El canal resuelve el tenant; el agente recibe `tenant_id`, nunca `schema_name` |
| No filtrar datos internos | Resultados sin IDs + `strip_internal_identifiers` |
| Emergencias, diagnósticos y dosis | Prompt (límites) + diálogos de evaluación |
| Ningún fallo silencioso | Errores del proveedor, salidas vacías y resúmenes fallidos se registran sin contenido del usuario |

## 6. Cómo cambiar el comportamiento

1. Escribir el caso como diálogo en `backend/tests/eval/dialogues.json`.
2. Ejecutar `pytest -m llm tests/eval` contra el modelo real.
3. Si falla, corregir la tool, la ficha o el resultado de la tool.
4. Tocar el prompt solo si el cambio es general (identidad, tono, límites) y sigue por
   debajo de 250 palabras. **Nunca** agregar una regla al prompt para un caso puntual
   (`CLAUDE.md`, regla 1).

## 7. Fuera de alcance actual

- Pago conversacional: la reserva queda `tentative`.
- Reprogramar o cancelar desde el chat: se hace desde la consola.
- Canales distintos de Telegram.
