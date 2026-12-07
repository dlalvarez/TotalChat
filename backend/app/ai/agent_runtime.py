"""One conversational agent per turn: the model talks, tools decide, the DB remembers.

Replaces the former intent interpreter (JSON proposal), the natural runtime and its
regex/template response guards. A turn is a bounded tool-calling loop over the
booking sheet; the model's final text is delivered as written, after a minimal
leak filter for internal identifiers.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime
import json
import logging
import re
from types import MappingProxyType
from typing import Any, Mapping, Protocol
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.ai.agent_prompt import (
    AGENT_PROMPT_VERSION,
    ConversationAssistantIdentity,
    build_agent_system_prompt,
    resolve_conversation_assistant_identity,
)
from app.ai.availability_tools import AvailabilityTools
from app.ai.booking_sheet import MAX_SUMMARY_CHARS, BookingSheet
from app.ai.booking_tools import BookingToolbox, make_booking_creator
from app.ai.pricing_tools import PricingTools
from app.ai.providers import LLMMessage, LLMProvider, LLMToolDefinition
from app.ai.service_tools import ServiceTools
from app.models.public import Tenant
from app.models.tenant import ConversationSession, Message
from app.tenancy.context import TenantContext


logger = logging.getLogger(__name__)

TECHNICAL_FALLBACK = (
    "No pude procesar tu mensaje en este momento. Por favor, intenta nuevamente."
)
MAX_TOOL_ROUNDS = 4
HISTORY_LIMIT = 20
HISTORY_SCAN = 200
SUMMARY_BATCH = 10
SUMMARY_PROMPT = """\
Resume en español, en máximo 5 frases, lo que el usuario y el asistente han hablado en
este chat de reservas: qué busca el usuario, qué decidió y qué quedó pendiente. Parte del
resumen anterior si existe. No incluyas números de documento, teléfonos ni direcciones.
Devuelve solo el resumen."""
MAX_MESSAGE_CHARS = 2_000
DEFAULT_TIMEZONE = "America/Bogota"


@dataclass(frozen=True, slots=True)
class ConversationTurnResult:
    content: str
    code: str
    metadata: Mapping[str, Any] = field(
        default_factory=lambda: MappingProxyType({
            "runtime": "booking_agent",
            "prompt_version": AGENT_PROMPT_VERSION,
        })
    )


class Toolbox(Protocol):
    sheet: BookingSheet

    @property
    def definitions(self) -> tuple[LLMToolDefinition, ...]: ...

    def execute(self, name: str, raw_arguments: str | None) -> Mapping[str, Any]: ...


ToolboxFactory = Callable[[BookingSheet, UUID], Toolbox]


class BookingAgentInvoker:
    """Channel-neutral agent; implements ``app.channels.base.ConversationAgentInvoker``."""

    def __init__(
        self,
        session: Session,
        llm_provider: LLMProvider,
        *,
        assistant_identity: ConversationAssistantIdentity | None = None,
        timezone: str = DEFAULT_TIMEZONE,
        channel: str = "telegram",
        toolbox_factory: ToolboxFactory | None = None,
        today: Callable[[], date] | None = None,
    ) -> None:
        self._session = session
        self._llm = llm_provider
        self._identity = resolve_conversation_assistant_identity(assistant_identity)
        self._channel = channel
        zone = ZoneInfo(timezone)
        self._today = today or (lambda: datetime.now(zone).date())
        self._toolbox_factory = toolbox_factory or self._default_toolbox

    def invoke(
        self,
        *,
        tenant_id: UUID,
        conversation: ConversationSession,
        message_text: str,
    ) -> ConversationTurnResult:
        sheet = BookingSheet.load(conversation.state)
        toolbox = self._toolbox_factory(sheet, tenant_id)
        messages = self._build_messages(sheet, conversation.id, message_text)
        try:
            content = self._run_loop(messages, toolbox)
        except Exception as exc:
            # Provider errors can carry request or credential material: log the type only.
            logger.warning("Booking agent turn failed exception_type=%s", type(exc).__name__)
            content, code = TECHNICAL_FALLBACK, "provider_error"
        else:
            if content.strip():
                content, code = strip_internal_identifiers(content), "agent_response"
                self._refresh_summary(conversation.id, toolbox.sheet)
            else:
                logger.warning("Booking agent turn failed reason=empty_model_output")
                content, code = TECHNICAL_FALLBACK, "empty_output"
        # Persist the sheet on every path: tools may already have written to the DB.
        conversation.state = toolbox.sheet.dump()
        return ConversationTurnResult(content=content, code=code)

    # ---- loop --------------------------------------------------------

    def _run_loop(self, messages: list[LLMMessage], toolbox: Toolbox) -> str:
        for _ in range(MAX_TOOL_ROUNDS):
            response = self._llm.complete(messages, tools=toolbox.definitions)
            if not response.tool_calls:
                return response.content or ""
            messages.append(LLMMessage(
                role="assistant", content=response.content or None, tool_calls=response.tool_calls,
            ))
            for call in response.tool_calls:
                result = toolbox.execute(call.name, call.arguments)
                messages.append(LLMMessage(
                    role="tool",
                    content=json.dumps(dict(result), ensure_ascii=False, default=str),
                    tool_call_id=call.id,
                ))
            # Keep the sheet the model sees in sync with what the tools just wrote.
            messages[1] = LLMMessage(role="system", content=toolbox.sheet.render())
        logger.info("Booking agent reached tool round limit rounds=%d", MAX_TOOL_ROUNDS)
        return self._llm.complete(messages).content or ""

    def _refresh_summary(self, conversation_id: UUID, sheet: BookingSheet) -> None:
        """Fold messages leaving the history window into the sheet summary.

        Runs only when at least SUMMARY_BATCH messages have left the window since
        the last summary, so long chats keep their context at one extra call per
        ten messages. Failures keep the previous summary.
        """

        total = self._session.scalar(
            select(func.count()).select_from(Message).where(Message.conversation_session_id == conversation_id)
        ) or 0
        leaving = total - HISTORY_LIMIT - sheet.summarized_messages
        if leaving < SUMMARY_BATCH:
            return
        older = self._session.scalars(
            select(Message)
            .where(Message.conversation_session_id == conversation_id)
            .order_by(Message.created_at, Message.id)
            .offset(sheet.summarized_messages)
            .limit(leaving)
        ).all()
        transcript = "\n".join(
            f"{'Usuario' if m.direction == 'incoming' else 'Asistente'}: {m.content[:500]}"
            for m in older if _is_visible(m)
        )
        previous = f"Resumen anterior: {sheet.summary}\n\n" if sheet.summary else ""
        try:
            response = self._llm.complete([
                LLMMessage(role="system", content=SUMMARY_PROMPT),
                LLMMessage(role="user", content=f"{previous}Conversación:\n{transcript}"),
            ])
        except Exception as exc:
            logger.warning("Conversation summary failed exception_type=%s", type(exc).__name__)
            return
        summary = strip_internal_identifiers((response.content or "").strip())
        if not summary:
            logger.warning("Conversation summary failed reason=empty_model_output")
            return
        sheet.summary = summary[:MAX_SUMMARY_CHARS]
        sheet.summarized_messages = total - HISTORY_LIMIT

    def _build_messages(
        self, sheet: BookingSheet, conversation_id: UUID, message_text: str
    ) -> list[LLMMessage]:
        messages = [
            LLMMessage(
                role="system",
                content=build_agent_system_prompt(self._identity, today=self._today()),
            ),
            LLMMessage(role="system", content=sheet.render()),
        ]
        for item in load_visible_history(self._session, conversation_id, current_text=message_text):
            messages.append(LLMMessage(
                role="user" if item.direction == "incoming" else "assistant",
                content=item.content[:MAX_MESSAGE_CHARS],
            ))
        messages.append(LLMMessage(role="user", content=message_text[:MAX_MESSAGE_CHARS]))
        return messages

    def _default_toolbox(self, sheet: BookingSheet, tenant_id: UUID) -> BookingToolbox:
        tenant_context = _active_tenant_context(self._session, tenant_id)
        return BookingToolbox(
            sheet,
            services=ServiceTools(tenant_id=tenant_id, session=self._session),
            pricing=PricingTools(tenant_id=tenant_id, session=self._session),
            availability=AvailabilityTools(tenant_id=tenant_id, session=self._session),
            create_booking=(
                make_booking_creator(self._session, tenant_context, channel=self._channel)
                if tenant_context is not None else None
            ),
            today=self._today,
        )


def _active_tenant_context(session: Session, tenant_id: UUID) -> TenantContext | None:
    """Rebuild the trusted tenant context from the backend-resolved tenant id.

    Keeps ``schema_name`` out of the channel-to-agent contract while giving the
    domain BookingService the context it requires.
    """

    tenant = session.get(Tenant, tenant_id)
    if tenant is None or tenant.status != "active":
        return None
    return TenantContext(tenant_id=tenant.id, slug=tenant.slug, schema_name=tenant.schema_name)


# ---- history ------------------------------------------------------------------


def load_visible_history(
    session: Session,
    conversation_id: UUID,
    *,
    current_text: str | None = None,
    limit: int = HISTORY_LIMIT,
) -> list[Message]:
    """Last ``limit`` delivered messages before the one being answered, oldest first.

    Anything newer than the current message (the user may have kept typing while
    this turn waited for the conversation lock) is left for its own turn. The
    current message is the newest incoming one with ``current_text``; without a
    match, the newest incoming message is assumed. Served by the index
    ``ix_messages_conversation_created`` (migration 011).
    """

    recent = list(session.scalars(
        select(Message)
        .where(Message.conversation_session_id == conversation_id)
        .order_by(Message.created_at.desc(), Message.id.desc())
        .limit(HISTORY_SCAN)
    ).all())
    incoming = [index for index, m in enumerate(recent) if m.direction == "incoming"]
    current = next(
        (index for index in incoming if current_text is not None and recent[index].content == current_text),
        incoming[0] if incoming else -1,
    )
    older = recent[current + 1:]
    return list(reversed([m for m in older if _is_visible(m)][:limit]))


def _is_visible(message: Message) -> bool:
    if message.direction == "incoming":
        return True
    return message.direction == "outgoing" and (message.raw_payload or {}).get("delivery_status") == "sent"


# ---- leak filter ------------------------------------------------------------------

_UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)
_TENANT_SCHEMA = re.compile(r"\btenant_[a-z][a-z0-9_]{0,55}\b")


def strip_internal_identifiers(text: str) -> str:
    """The only output filter allowed (CLAUDE.md rule 3): remove internal identifiers."""

    cleaned = _UUID.sub("", text)
    cleaned = _TENANT_SCHEMA.sub("", cleaned)
    if cleaned != text:
        logger.warning("Booking agent output contained internal identifiers; removed")
    return cleaned
