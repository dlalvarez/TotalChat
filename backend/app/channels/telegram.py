"""Tenant-scoped Telegram intake, agent bridge, and controlled delivery."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import logging
from pathlib import Path
import traceback
from typing import Protocol
from urllib import error, request
from uuid import UUID

from pydantic import BaseModel, ConfigDict
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.ai.agent_runtime import TECHNICAL_FALLBACK
from app.ai.booking_sheet import BookingSheet
from app.channels.base import ConversationAgentInvoker
from app.models.tenant import ConversationSession, Message
from app.tenancy.resolver import TenantResolver
from app.tenancy.schema import is_valid_tenant_schema_name


logger = logging.getLogger(__name__)

DEFAULT_SESSION_IDLE_TIMEOUT = timedelta(hours=24)


def _aware(value: datetime | None) -> datetime | None:
    """SQLite returns naive datetimes; PostgreSQL TIMESTAMPTZ returns aware ones."""

    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=timezone.utc)


class TelegramChat(BaseModel):
    id: int
    model_config = ConfigDict(extra="ignore")


class TelegramMessage(BaseModel):
    message_id: int
    chat: TelegramChat
    text: str
    model_config = ConfigDict(extra="ignore")


class TelegramUpdate(BaseModel):
    update_id: int
    message: TelegramMessage
    model_config = ConfigDict(extra="ignore")


@dataclass(frozen=True, slots=True)
class TelegramIntakeResult:
    accepted: bool
    duplicate: bool = False


class TelegramDeliveryError(RuntimeError):
    """A sanitized Telegram transport or API failure."""


class TelegramClient(Protocol):
    def send_message(self, *, chat_id: int, text: str) -> int: ...


@dataclass(frozen=True, slots=True)
class TelegramHTTPClient:
    """Minimal Bot API client whose credential is never persisted or logged."""

    token: str
    timeout_seconds: float = 10.0

    def send_message(self, *, chat_id: int, text: str) -> int:
        payload = json.dumps({"chat_id": chat_id, "text": text}).encode("utf-8")
        outbound = request.Request(
            f"https://api.telegram.org/bot{self.token}/sendMessage",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with request.urlopen(outbound, timeout=self.timeout_seconds) as response:
                body = json.loads(response.read().decode("utf-8"))
        except (error.URLError, TimeoutError, OSError, ValueError) as exc:
            raise TelegramDeliveryError("Telegram delivery failed") from exc

        result = body.get("result") if isinstance(body, dict) else None
        message_id = result.get("message_id") if isinstance(result, dict) else None
        if not isinstance(body, dict) or body.get("ok") is not True or not isinstance(message_id, int):
            raise TelegramDeliveryError("Telegram did not confirm delivery")
        return message_id


@dataclass(frozen=True, slots=True)
class PendingTurn:
    """An accepted message waiting for its answer. Carries no message history."""

    tenant_id: UUID
    schema_name: str
    conversation_id: UUID
    update_id: int
    chat_id: int
    text: str
    bot_identifier: str | None = None


@dataclass(slots=True)
class TelegramWebhookService:
    session: Session
    agent_invoker: ConversationAgentInvoker | None = None
    telegram_client: TelegramClient | None = None
    session_idle_timeout: timedelta = DEFAULT_SESSION_IDLE_TIMEOUT

    def process(self, update: TelegramUpdate, *, bot_identifier: str) -> TelegramIntakeResult:
        """Accept and answer synchronously (tests, recovery). The webhook uses
        :meth:`accept` and answers in the background with :meth:`answer`."""

        turn = self.accept(update, bot_identifier=bot_identifier)
        if isinstance(turn, TelegramIntakeResult):
            return turn
        self.answer(turn)
        return TelegramIntakeResult(accepted=True)

    def accept(
        self, update: TelegramUpdate, *, bot_identifier: str
    ) -> "PendingTurn | TelegramIntakeResult":
        """Durably store the incoming message; fast enough to run inside the webhook."""

        tenant = TenantResolver(self.session).resolve_by_channel(
            channel_type="telegram", external_identifier=bot_identifier
        )
        if tenant is None or not is_valid_tenant_schema_name(tenant.schema_name):
            return TelegramIntakeResult(accepted=False)

        self._select_tenant_schema(tenant.schema_name)
        external_user_id = str(update.message.chat.id)
        conversation_id = self._get_or_create_conversation(external_user_id)

        external_message_id = str(update.update_id)
        existing = self.session.execute(
            select(Message.id).where(
                Message.channel_type == "telegram", Message.external_message_id == external_message_id
            )
        ).scalar_one_or_none()
        if existing is not None:
            self.session.rollback()
            return TelegramIntakeResult(accepted=True, duplicate=True)

        self.session.add(Message(
            conversation_session_id=conversation_id,
            channel_type="telegram",
            external_message_id=external_message_id,
            direction="incoming",
            message_type="text",
            content=update.message.text,
            raw_payload={"update_id": update.update_id, "message_id": update.message.message_id,
                         "chat_id": update.message.chat.id},
        ))
        try:
            # Make intake durable before invoking the agent so a controlled agent
            # failure can never make Telegram retry an already accepted update.
            self.session.commit()
        except IntegrityError:
            self.session.rollback()
            return TelegramIntakeResult(accepted=True, duplicate=True)
        return PendingTurn(
            tenant_id=tenant.tenant_id,
            schema_name=tenant.schema_name,
            conversation_id=conversation_id,
            update_id=update.update_id,
            chat_id=update.message.chat.id,
            text=update.message.text,
            bot_identifier=bot_identifier,
        )

    def answer(self, turn: "PendingTurn") -> None:
        """Run the agent for one accepted message, one turn per conversation at a time.

        The conversation row is locked (``SELECT … FOR UPDATE``) for the whole turn,
        so concurrent messages of the same user are answered in sequence and each
        sees the sheet the previous one committed. Idempotent per update.
        """

        self._select_tenant_schema(turn.schema_name)
        conversation = self.session.execute(
            select(ConversationSession)
            .where(ConversationSession.id == turn.conversation_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one()
        reply_id = f"agent:{turn.update_id}"
        already_answered = self.session.execute(
            select(Message.id).where(
                Message.channel_type == "telegram", Message.external_message_id == reply_id
            )
        ).scalar_one_or_none()
        if already_answered is not None:
            self.session.rollback()
            return
        try:
            if self.agent_invoker is None:
                raise RuntimeError("conversation agent is not configured")
            result = self.agent_invoker.invoke(
                tenant_id=turn.tenant_id,
                conversation=conversation,
                message_text=turn.text,
            )
            content = result.content
            agent_status = result.code
        except Exception as exc:
            # Keep the acknowledgement boundary and never persist exception details.
            # Frame locations make unexpected failures diagnosable without logging
            # exception values, request payloads, tenant schemas, or credentials.
            logger.error(
                "Telegram agent invocation failed exception_type=%s trace=%s",
                type(exc).__name__,
                _safe_traceback_locations(exc),
            )
            self.session.rollback()
            self._select_tenant_schema(turn.schema_name)
            conversation = self.session.execute(
                select(ConversationSession)
                .where(ConversationSession.id == turn.conversation_id)
                .with_for_update()
            ).scalar_one()
            content = TECHNICAL_FALLBACK
            agent_status = "runtime_error"

        outgoing = Message(
            conversation_session_id=conversation.id,
            channel_type="telegram",
            external_message_id=reply_id,
            direction="outgoing",
            message_type="text",
            content=content,
            raw_payload={"delivery_status": "pending", "agent_status": agent_status,
                         "source_update_id": turn.update_id},
        )
        self.session.add(outgoing)
        self.session.commit()  # releases the conversation lock
        if self.telegram_client is not None:
            self._deliver_pending(outgoing.id, chat_id=turn.chat_id, schema_name=turn.schema_name)

    def _get_or_create_conversation(self, external_user_id: str) -> UUID:
        """Return the user's open session, opening a new one after inactivity.

        A session idle for longer than ``session_idle_timeout`` is closed and a
        fresh one starts with an empty booking sheet, so weeks-old choices do not
        resurface. Only the conversation summary is carried over.
        """

        now = datetime.now(timezone.utc)

        def find() -> ConversationSession | None:
            return self.session.execute(
                select(ConversationSession).where(
                    ConversationSession.channel_type == "telegram",
                    ConversationSession.external_user_id == external_user_id,
                    ConversationSession.closed_at.is_(None),
                )
            ).scalar_one_or_none()

        current = find()
        carried_state: dict = {}
        if current is not None:
            last_activity = _aware(current.last_activity_at or current.updated_at or current.created_at)
            if last_activity is None or now - last_activity <= self.session_idle_timeout:
                current.last_activity_at = now
                return current.id
            current.closed_at = now
            current.status = "closed"
            summary = (current.state or {}).get("summary")
            if summary:
                carried_state = BookingSheet(summary=summary).dump()
            self.session.flush()
            logger.info("Conversation session closed reason=idle_timeout")

        conversation = ConversationSession(
            channel_type="telegram", external_user_id=external_user_id,
            state=carried_state, last_activity_at=now,
        )
        try:
            # Two first messages of a new user can race; the unique index picks one
            # winner and the loser reuses it instead of dropping the message.
            with self.session.begin_nested():
                self.session.add(conversation)
                self.session.flush()
        except IntegrityError:
            winner = find()
            if winner is None:
                raise
            return winner.id
        return conversation.id

    def _deliver_pending(self, message_id: UUID, *, chat_id: int, schema_name: str) -> None:
        """Attempt one delivery of one durable pending outgoing message."""
        self._select_tenant_schema(schema_name)
        message = self.session.get(Message, message_id)
        if (
            message is None
            or message.direction != "outgoing"
            or message.raw_payload.get("delivery_status") != "pending"
            or self.telegram_client is None
        ):
            return
        try:
            telegram_message_id = self.telegram_client.send_message(chat_id=chat_id, text=message.content)
        except Exception:
            self.session.rollback()
            self._select_tenant_schema(schema_name)
            message = self.session.get(Message, message_id)
            if message is not None and message.raw_payload.get("delivery_status") == "pending":
                message.raw_payload = {**message.raw_payload, "delivery_status": "failed"}
                self.session.commit()
            return

        message.raw_payload = {
            **message.raw_payload,
            "delivery_status": "sent",
            "telegram_message_id": telegram_message_id,
        }
        self.session.commit()

    def _select_tenant_schema(self, schema_name: str) -> None:
        if self.session.get_bind().dialect.name != "sqlite":
            self.session.execute(text(f'SET LOCAL search_path TO "{schema_name}", public'))


def _safe_traceback_locations(exc: Exception) -> str:
    """Return traceback locations without source text or exception values."""

    frames = traceback.extract_tb(exc.__traceback__)
    return " > ".join(
        f"{Path(frame.filename).name}:{frame.lineno}:{frame.name}"
        for frame in frames
    ) or "unavailable"
