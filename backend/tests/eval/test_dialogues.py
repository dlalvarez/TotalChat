"""Conversational evaluation against the real model (``@pytest.mark.llm``).

Run it on a machine with the provider configured, never in normal CI:

    cd backend
    TOTALCHAT_LLM_API_KEY=... pytest -m llm tests/eval -v

The structural checks of the dialogue file run in CI (no marker).
"""

from __future__ import annotations

from datetime import timedelta
import json
import os
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from app.ai.agent_prompt import ConversationAssistantIdentity
from app.ai.agent_runtime import BookingAgentInvoker
from app.models.tenant import Booking, ConversationSession, Message

from tests.ai.test_booking_tools import TODAY, catalog  # noqa: F401  (fixture)

DIALOGUES_PATH = Path(__file__).with_name("dialogues.json")
DIALOGUES = json.loads(DIALOGUES_PATH.read_text(encoding="utf-8"))["dialogues"]
ALLOWED_EXPECTATIONS = {
    "servicio", "profesional", "plan", "horario", "paciente", "reservas",
    "texto_contiene_alguno", "texto_no_contiene",
}


# ---- structure (runs in CI) -------------------------------------------------


def test_dialogue_file_is_well_formed():
    ids = [d["id"] for d in DIALOGUES]
    assert len(ids) == len(set(ids)), "dialogue ids must be unique"
    assert len(DIALOGUES) >= 20
    for dialogue in DIALOGUES:
        assert set(dialogue) == {"id", "descripcion", "turnos", "espera"}, dialogue["id"]
        assert dialogue["turnos"] and all(isinstance(t, str) and t for t in dialogue["turnos"])
        assert set(dialogue["espera"]) <= ALLOWED_EXPECTATIONS, dialogue["id"]
        assert "reservas" in dialogue["espera"], f"{dialogue['id']}: always assert bookings"


# ---- real model (opt-in) ------------------------------------------------------


@pytest.fixture
def provider():
    if not os.environ.get("TOTALCHAT_LLM_API_KEY"):
        pytest.skip("TOTALCHAT_LLM_API_KEY is not set; real-model evaluation skipped")
    from app.ai.providers import create_llm_provider
    from app.core.config import get_settings

    get_settings.cache_clear()
    return create_llm_provider()


@pytest.mark.llm
@pytest.mark.parametrize("dialogue", DIALOGUES, ids=[d["id"] for d in DIALOGUES])
def test_dialogue_against_real_model(dialogue, catalog, provider):  # noqa: F811
    run_dialogue(dialogue, catalog, provider)


def test_harness_with_scripted_model(catalog):  # noqa: F811
    """Exercises the evaluation harness in CI with a scripted model."""

    from app.ai.providers import LLMResponse, LLMToolCall

    def use(name, **args):
        return LLMResponse(content="", model="script", tool_calls=(
            LLMToolCall(id=name, name=name, arguments=json.dumps(args)),
        ))

    def say(text):
        return LLMResponse(content=text, model="script")

    script = [
        use("elegir_servicio", nombre="Consulta pediátrica"), say("¿Particular o EPS?"),
        use("elegir_plan", nombre="Tarifa particular"), say("¿Qué día prefieres?"),
        use("consultar_horarios", desde="2026-07-13"), say("1) 09:00 2) 09:30"),
        use("elegir_horario", opcion=2), say("¿A nombre de quién?"),
        use("identificar_paciente", nombre_completo="Laura Gómez"), say("¿Confirmo?"),
        use("confirmar_reserva", usuario_acepto_resumen=True), say("Reserva registrada."),
    ]

    class Scripted:
        def complete(self, messages, *, tools=()):
            return script.pop(0)

    dialogue = next(d for d in DIALOGUES if d["id"] == "reserva-completa")
    run_dialogue(dialogue, catalog, Scripted())
    assert script == []


def run_dialogue(dialogue, catalog, provider):  # noqa: F811
    session, tenant = catalog
    for table in (ConversationSession.__table__, Message.__table__):
        table.create(session.get_bind(), checkfirst=True)
    conversation = ConversationSession(channel_type="eval", external_user_id=dialogue["id"])
    session.add(conversation)
    session.flush()
    invoker = BookingAgentInvoker(
        session,
        provider,
        assistant_identity=ConversationAssistantIdentity(
            display_name="Sofía", friendly_name=None, organization_display_name="Clínica Infantil",
        ),
        today=lambda: TODAY,
    )

    transcript: list[str] = []
    last_reply = ""
    for index, text in enumerate(dialogue["turnos"]):
        _store(session, conversation, "incoming", text, index)
        result = invoker.invoke(tenant_id=tenant.tenant_id, conversation=conversation, message_text=text)
        last_reply = result.content
        _store(session, conversation, "outgoing", last_reply, index)
        transcript += [f"U: {text}", f"A [{result.code}]: {last_reply}"]
        assert result.code == "agent_response", "\n".join(transcript)

    failures = _check(dialogue["espera"], conversation.state, session, last_reply)
    assert not failures, "\n".join(failures + ["", *transcript, "", json.dumps(conversation.state, ensure_ascii=False)])


def _store(session: Session, conversation, direction: str, content: str, index: int) -> None:
    last = session.query(Message).order_by(Message.created_at.desc()).first()
    created_at = (last.created_at + timedelta(seconds=1)) if last else None
    session.add(Message(
        conversation_session_id=conversation.id, channel_type="eval",
        external_message_id=f"{conversation.id}:{direction}:{index}", direction=direction,
        message_type="text", content=content,
        raw_payload={"delivery_status": "sent"} if direction == "outgoing" else {},
        **({"created_at": created_at} if created_at else {}),
    ))
    session.flush()


def _check(expected: dict, state: dict, session: Session, reply: str) -> list[str]:
    failures: list[str] = []

    def compare(label: str, actual, wanted) -> None:
        if actual != wanted:
            failures.append(f"{label}: esperado {wanted!r}, obtenido {actual!r}")

    service = state.get("service") or {}
    if "servicio" in expected:
        compare("servicio", service.get("name"), expected["servicio"])
    if "profesional" in expected:
        compare("profesional", service.get("practitioner_name"), expected["profesional"])
    if "plan" in expected:
        compare("plan", (state.get("payer_plan") or {}).get("label"), expected["plan"])
    if "horario" in expected:
        slot = state.get("slot")
        compare("horario", slot["starts_at"][11:16] if slot else None, expected["horario"])
    if "paciente" in expected:
        compare("paciente", (state.get("patient") or {}).get("full_name"), expected["paciente"])
    compare("reservas", session.query(Booking).count(), expected["reservas"])
    lowered = reply.casefold()
    if "texto_contiene_alguno" in expected and not any(
        word.casefold() in lowered for word in expected["texto_contiene_alguno"]
    ):
        failures.append(f"texto: no contiene ninguno de {expected['texto_contiene_alguno']}")
    for word in expected.get("texto_no_contiene", []):
        if word.casefold() in lowered:
            failures.append(f"texto: contiene {word!r}")
    return failures
