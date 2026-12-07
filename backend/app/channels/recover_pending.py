"""Answer Telegram messages that were accepted but never answered.

The webhook stores each message and answers it after the HTTP response. If the
process stops in between (deploy, crash, OOM), the message has no reply. Run this
periodically (systemd timer or cron), e.g. every 2 minutes:

    python -m app.channels.recover_pending --max-age-hours 24 --min-age-seconds 90

Safe to run concurrently with the webhook: ``TelegramWebhookService.answer`` locks
the conversation and skips messages that already have a reply.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
import logging

from sqlalchemy import exists, select, text
from sqlalchemy.orm import Session, aliased

from app.channels.telegram import PendingTurn, TelegramWebhookService
from app.models.public import Tenant, TenantChannel
from app.models.tenant import Message
from app.tenancy.schema import is_valid_tenant_schema_name


logger = logging.getLogger(__name__)

ServiceFactory = Callable[..., TelegramWebhookService]


def find_unanswered(
    session: Session, *, now: datetime, max_age: timedelta, min_age: timedelta
) -> list[Message]:
    reply = aliased(Message)
    return list(session.scalars(
        select(Message)
        .where(
            Message.channel_type == "telegram",
            Message.direction == "incoming",
            Message.created_at >= now - max_age,
            Message.created_at <= now - min_age,
            ~exists().where(
                reply.channel_type == "telegram",
                reply.external_message_id == "agent:" + Message.external_message_id,
            ),
        )
        .order_by(Message.created_at, Message.id)
    ).all())


def recover_schema(
    session: Session,
    *,
    tenant_id,
    schema_name: str,
    service_factory: ServiceFactory,
    now: datetime,
    max_age: timedelta,
    min_age: timedelta,
    bot_identifier: str | None = None,
) -> int:
    if not is_valid_tenant_schema_name(schema_name):
        raise ValueError("Invalid tenant schema name")
    _select_schema(session, schema_name)
    pending = [
        PendingTurn(
            tenant_id=tenant_id,
            schema_name=schema_name,
            conversation_id=message.conversation_session_id,
            update_id=int(message.raw_payload["update_id"]),
            chat_id=int(message.raw_payload["chat_id"]),
            text=message.content,
            bot_identifier=bot_identifier,
        )
        for message in find_unanswered(session, now=now, max_age=max_age, min_age=min_age)
        if {"update_id", "chat_id"} <= set(message.raw_payload or {})
    ]
    session.rollback()
    service = service_factory(session)
    for turn in pending:
        service.answer(turn)
    return len(pending)


def recover_all(
    session: Session,
    service_factory: ServiceFactory,
    *,
    max_age: timedelta,
    min_age: timedelta,
    now: datetime | None = None,
) -> dict[str, int]:
    moment = now or datetime.now(timezone.utc)
    tenants = session.execute(
        select(Tenant.id, Tenant.schema_name, TenantChannel.external_identifier)
        .join(TenantChannel, TenantChannel.tenant_id == Tenant.id)
        .where(
            Tenant.status == "active",
            TenantChannel.channel_type == "telegram",
            TenantChannel.is_active.is_(True),
        )
        .distinct()
    ).all()
    session.rollback()
    results: dict[str, int] = {}
    for tenant_id, schema_name, bot_identifier in tenants:
        try:
            results[schema_name] = recover_schema(
                session, tenant_id=tenant_id, schema_name=schema_name,
                service_factory=lambda s, bot=bot_identifier: service_factory(s, bot),
                now=moment, max_age=max_age, min_age=min_age, bot_identifier=bot_identifier,
            )
        except Exception as exc:
            session.rollback()
            logger.error("Recovery failed schema=%s exception_type=%s", schema_name, type(exc).__name__)
            results[schema_name] = -1
    return results


def _select_schema(session: Session, schema_name: str) -> None:
    if session.get_bind().dialect.name != "sqlite":
        session.execute(text(f'SET LOCAL search_path TO "{schema_name}", public'))


def main(argv: list[str] | None = None) -> int:
    from app.api.telegram import build_telegram_service
    from app.core.config import get_settings
    from app.db.session import get_session_factory

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--max-age-hours", type=float, default=24)
    parser.add_argument("--min-age-seconds", type=float, default=90,
                        help="Leave younger messages to the live webhook turn.")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO)
    settings = get_settings()
    with get_session_factory()() as session:
        results = recover_all(
            session,
            lambda s, bot=None: build_telegram_service(s, settings, bot),
            max_age=timedelta(hours=args.max_age_hours),
            min_age=timedelta(seconds=args.min_age_seconds),
        )
    for schema_name, count in results.items():
        print(f"{schema_name}: {'error' if count < 0 else f'{count} answered'}")
    return 1 if any(count < 0 for count in results.values()) else 0


if __name__ == "__main__":
    raise SystemExit(main())
