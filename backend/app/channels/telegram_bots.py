"""One Telegram bot per tenant: webhook secret verification and token lookup.

- The webhook secret of each bot is stored only as a hash in
  ``public.tenant_channels.webhook_secret_hash`` (``sha256:<hex>``). Telegram
  sends it in the ``X-Telegram-Bot-Api-Secret-Token`` header.
- The bot token never touches the database: it is read from
  ``$TOTALCHAT_TELEGRAM_TOKENS_DIR/<bot_identifier>`` (one file per bot, mode 600).

Register or rotate a bot with:

    python -m app.channels.telegram_bots --tenant-slug clinica-norte --bot-identifier clinica_norte_bot
"""

from __future__ import annotations

import argparse
import getpass
import hashlib
import hmac
import os
from pathlib import Path
import re
import sys

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.public import Tenant, TenantChannel

BOT_IDENTIFIER_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{4,63}$")
SECRET_RE = re.compile(r"^[A-Za-z0-9_-]{32,256}$")
_HASH_PREFIX = "sha256:"


def is_valid_bot_identifier(value: str) -> bool:
    return bool(BOT_IDENTIFIER_RE.fullmatch(value))


def hash_webhook_secret(secret: str) -> str:
    # The secret is a random 32+ character token, not a human password, so a fast
    # hash is sufficient and keeps per-request verification cheap.
    return _HASH_PREFIX + hashlib.sha256(secret.encode("utf-8")).hexdigest()


def verify_webhook_secret(presented: str | None, stored_hash: str | None) -> bool:
    if not presented or not stored_hash or not stored_hash.startswith(_HASH_PREFIX):
        return False
    return hmac.compare_digest(hash_webhook_secret(presented), stored_hash)


def find_active_channel(session: Session, bot_identifier: str) -> TenantChannel | None:
    if not is_valid_bot_identifier(bot_identifier):
        return None
    return session.execute(
        select(TenantChannel)
        .join(Tenant, Tenant.id == TenantChannel.tenant_id)
        .where(
            TenantChannel.channel_type == "telegram",
            TenantChannel.external_identifier == bot_identifier,
            TenantChannel.is_active.is_(True),
            Tenant.status == "active",
        )
    ).scalar_one_or_none()


def read_bot_token(tokens_dir: str | None, bot_identifier: str) -> str | None:
    """Token for one bot from its own file; None when not configured."""

    if not tokens_dir or not is_valid_bot_identifier(bot_identifier):
        return None
    path = Path(tokens_dir) / bot_identifier
    try:
        token = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return token or None


def register_bot(session: Session, *, tenant_slug: str, bot_identifier: str, webhook_secret: str) -> str:
    """Create or rotate the Telegram channel of a tenant. Returns the action taken."""

    if not is_valid_bot_identifier(bot_identifier):
        raise ValueError("bot identifier must be the bot username without @ (5-64 chars, letters, digits, _)")
    if not SECRET_RE.fullmatch(webhook_secret):
        raise ValueError("webhook secret must be 32-256 chars of A-Z a-z 0-9 _ - (Telegram's format)")
    tenant = session.scalar(select(Tenant).where(Tenant.slug == tenant_slug, Tenant.status == "active"))
    if tenant is None:
        raise ValueError("active tenant not found")
    channel = session.scalar(select(TenantChannel).where(
        TenantChannel.channel_type == "telegram", TenantChannel.external_identifier == bot_identifier,
    ))
    if channel is not None and channel.tenant_id != tenant.id:
        raise ValueError("this bot is already registered to another tenant")
    action = "rotated" if channel is not None else "created"
    if channel is None:
        channel = TenantChannel(tenant_id=tenant.id, channel_type="telegram", external_identifier=bot_identifier)
        session.add(channel)
    channel.webhook_secret_hash = hash_webhook_secret(webhook_secret)
    channel.is_active = True
    session.commit()
    return action


def main(argv: list[str] | None = None) -> int:
    from app.db.session import get_session_factory

    parser = argparse.ArgumentParser(description="Register or rotate a tenant's Telegram bot.")
    parser.add_argument("--tenant-slug", required=True)
    parser.add_argument("--bot-identifier", required=True, help="Bot username without @")
    args = parser.parse_args(argv)
    secret = os.environ.get("TOTALCHAT_TELEGRAM_BOT_WEBHOOK_SECRET") or getpass.getpass("Webhook secret: ")
    try:
        with get_session_factory()() as session:
            action = register_bot(
                session, tenant_slug=args.tenant_slug, bot_identifier=args.bot_identifier, webhook_secret=secret,
            )
    except ValueError as exc:
        print(f"Telegram bot registration failed: {exc}", file=sys.stderr)
        return 2
    print(f"telegram bot {args.bot_identifier}: {action}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
