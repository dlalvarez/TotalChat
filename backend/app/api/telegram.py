from collections.abc import Callable
from datetime import timedelta
import logging
import secrets
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Body, Depends, Header, HTTPException
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.ai.agent_prompt import ConversationAssistantIdentity
from app.ai.agent_runtime import BookingAgentInvoker
from app.ai.providers import create_llm_provider
from app.channels.telegram_bots import find_active_channel, read_bot_token, verify_webhook_secret
from app.channels.telegram import (
    PendingTurn,
    TelegramHTTPClient,
    TelegramUpdate,
    TelegramWebhookService,
)
from app.core.config import Settings, get_settings
from app.db.session import get_db_session, get_session_factory

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/webhooks/telegram", tags=["telegram"])

TELEGRAM_SECRET_HEADER = "X-Telegram-Bot-Api-Secret-Token"


def get_telegram_service(
    session: Session = Depends(get_db_session), settings: Settings = Depends(get_settings)
) -> TelegramWebhookService:
    return build_telegram_service(session, settings)


def build_telegram_service(
    session: Session, settings: Settings, bot_identifier: str | None = None
) -> TelegramWebhookService:
    token = bot_token_for(settings, bot_identifier)
    client = TelegramHTTPClient(token) if token else None
    invoker = BookingAgentInvoker(
        session,
        create_llm_provider(),
        assistant_identity=ConversationAssistantIdentity(
            display_name=settings.assistant_display_name,
            friendly_name=settings.assistant_friendly_name,
            organization_display_name=settings.organization_display_name,
        ),
        timezone=settings.business_timezone,
        channel="telegram",
    )
    return TelegramWebhookService(
        session,
        agent_invoker=invoker,
        telegram_client=client,
        session_idle_timeout=timedelta(hours=settings.session_idle_hours),
    )


def bot_token_for(settings: Settings, bot_identifier: str | None) -> str | None:
    """The legacy single bot uses TOTALCHAT_TELEGRAM_BOT_TOKEN; others, their token file."""

    if bot_identifier is None or bot_identifier == settings.telegram_bot_identifier:
        return settings.telegram_bot_token or read_bot_token(settings.telegram_tokens_dir, bot_identifier or "")
    return read_bot_token(settings.telegram_tokens_dir, bot_identifier)


TurnAnswerer = Callable[[PendingTurn], None]


def get_turn_answerer(settings: Settings = Depends(get_settings)) -> TurnAnswerer:
    """Answer an accepted turn after the response, in a session of its own.

    The request session is closed by then. A crash here leaves the incoming
    message without a reply; ``app.channels.recover_pending`` answers it later.
    """

    def answer(turn: PendingTurn) -> None:
        with get_session_factory()() as session:
            try:
                build_telegram_service(session, settings, turn.bot_identifier).answer(turn)
            except Exception as exc:
                logger.error("Telegram background turn failed exception_type=%s", type(exc).__name__)

    return answer


@router.post("")
def telegram_webhook_with_header_secret(
    background_tasks: BackgroundTasks,
    payload: Any = Body(default=None),
    secret_token: str | None = Header(default=None, alias=TELEGRAM_SECRET_HEADER),
    settings: Settings = Depends(get_settings),
    service: TelegramWebhookService = Depends(get_telegram_service),
    answer_turn: TurnAnswerer = Depends(get_turn_answerer),
) -> dict[str, bool]:
    """Preferred entry point: Telegram sends the secret in a header, not the URL.

    Register it with ``setWebhook(url=<base>/api/webhooks/telegram,
    secret_token=<TOTALCHAT_TELEGRAM_WEBHOOK_SECRET>)``.
    """

    return _handle_update(payload, secret_token, settings, service, background_tasks, answer_turn)


@router.post("/{webhook_secret}")
def telegram_webhook(
    webhook_secret: str,
    background_tasks: BackgroundTasks,
    payload: Any = Body(default=None),
    settings: Settings = Depends(get_settings),
    service: TelegramWebhookService = Depends(get_telegram_service),
    answer_turn: TurnAnswerer = Depends(get_turn_answerer),
) -> dict[str, bool]:
    """Legacy entry point with the secret in the path; kept for existing webhooks.

    Deprecated: the path ends up in proxy access logs. Migrate to the header route.
    """

    return _handle_update(payload, webhook_secret, settings, service, background_tasks, answer_turn)


def _handle_update(
    payload: Any,
    presented_secret: str | None,
    settings: Settings,
    service: TelegramWebhookService,
    background_tasks: BackgroundTasks,
    answer_turn: TurnAnswerer,
) -> dict[str, bool]:
    configured_secret = settings.telegram_webhook_secret
    # Authenticate before looking at the body, so unauthenticated callers learn
    # nothing about the expected payload shape.
    if (
        not configured_secret
        or not presented_secret
        or not secrets.compare_digest(presented_secret, configured_secret)
    ):
        raise HTTPException(status_code=404, detail="Webhook not found")
    bot_identifier = settings.telegram_bot_identifier
    if not bot_identifier:
        raise HTTPException(status_code=503, detail="Telegram channel is not configured")

    update = _parse_supported_update(payload)
    if update is None:
        # Photos, stickers, edits, callbacks and other update kinds are not handled
        # yet. Acknowledge them so Telegram does not retry the same update forever.
        return {"ok": True}

    # Telegram receives 200 even when this backend cannot map the bot to an
    # active tenant. No tenant-scoped data is touched in that case. The message is
    # stored before replying; the slow agent turn runs after the 200 is sent, so
    # Telegram never times out and retries while the model is thinking.
    turn = service.accept(update, bot_identifier=bot_identifier)
    if isinstance(turn, PendingTurn):
        background_tasks.add_task(answer_turn, turn)
    return {"ok": True}


def _parse_supported_update(payload: Any) -> TelegramUpdate | None:
    try:
        return TelegramUpdate.model_validate(payload)
    except ValidationError:
        logger.info(
            "Telegram update ignored reason=unsupported_kind keys=%s",
            ",".join(sorted(k for k in payload if isinstance(k, str)))[:120]
            if isinstance(payload, dict) else type(payload).__name__,
        )
        return None


@router.post("/bots/{bot_identifier}")
def telegram_bot_webhook(
    bot_identifier: str,
    background_tasks: BackgroundTasks,
    payload: Any = Body(default=None),
    secret_token: str | None = Header(default=None, alias=TELEGRAM_SECRET_HEADER),
    session: Session = Depends(get_db_session),
    service: TelegramWebhookService = Depends(get_telegram_service),
    answer_turn: TurnAnswerer = Depends(get_turn_answerer),
) -> dict[str, bool]:
    """Multi-tenant entry point: one route per bot, one secret per bot.

    The tenant comes from ``public.tenant_channels`` by bot identifier and the
    header secret is checked against that channel's hash, so a secret leaked
    for one tenant's bot cannot inject messages into another tenant.
    """

    channel = find_active_channel(session, bot_identifier)
    if channel is None or not verify_webhook_secret(secret_token, channel.webhook_secret_hash):
        raise HTTPException(status_code=404, detail="Webhook not found")
    session.rollback()  # end the lookup transaction before tenant-scoped work
    update = _parse_supported_update(payload)
    if update is None:
        return {"ok": True}
    turn = service.accept(update, bot_identifier=bot_identifier)
    if isinstance(turn, PendingTurn):
        background_tasks.add_task(answer_turn, turn)
    return {"ok": True}

