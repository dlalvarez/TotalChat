import logging
import secrets
from typing import Any

from fastapi import APIRouter, Body, Depends, Header, HTTPException
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.ai.agent_prompt import ConversationAssistantIdentity
from app.ai.agent_runtime import BookingAgentInvoker
from app.ai.providers import create_llm_provider
from app.channels.telegram import TelegramHTTPClient, TelegramUpdate, TelegramWebhookService
from app.core.config import Settings, get_settings
from app.db.session import get_db_session

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/webhooks/telegram", tags=["telegram"])

TELEGRAM_SECRET_HEADER = "X-Telegram-Bot-Api-Secret-Token"


def get_telegram_service(
    session: Session = Depends(get_db_session), settings: Settings = Depends(get_settings)
) -> TelegramWebhookService:
    client = TelegramHTTPClient(settings.telegram_bot_token) if settings.telegram_bot_token else None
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
    return TelegramWebhookService(session, agent_invoker=invoker, telegram_client=client)


@router.post("")
def telegram_webhook_with_header_secret(
    payload: Any = Body(default=None),
    secret_token: str | None = Header(default=None, alias=TELEGRAM_SECRET_HEADER),
    settings: Settings = Depends(get_settings),
    service: TelegramWebhookService = Depends(get_telegram_service),
) -> dict[str, bool]:
    """Preferred entry point: Telegram sends the secret in a header, not the URL.

    Register it with ``setWebhook(url=<base>/api/webhooks/telegram,
    secret_token=<TOTALCHAT_TELEGRAM_WEBHOOK_SECRET>)``.
    """

    return _handle_update(payload, secret_token, settings, service)


@router.post("/{webhook_secret}")
def telegram_webhook(
    webhook_secret: str,
    payload: Any = Body(default=None),
    settings: Settings = Depends(get_settings),
    service: TelegramWebhookService = Depends(get_telegram_service),
) -> dict[str, bool]:
    """Legacy entry point with the secret in the path; kept for existing webhooks.

    Deprecated: the path ends up in proxy access logs. Migrate to the header route.
    """

    return _handle_update(payload, webhook_secret, settings, service)


def _handle_update(
    payload: Any,
    presented_secret: str | None,
    settings: Settings,
    service: TelegramWebhookService,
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
    # active tenant. No tenant-scoped data is touched in that case.
    service.process(update, bot_identifier=bot_identifier)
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
