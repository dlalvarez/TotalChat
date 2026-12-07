import pytest

from app.api.telegram import bot_token_for
from app.channels.telegram_bots import (
    hash_webhook_secret,
    is_valid_bot_identifier,
    read_bot_token,
    verify_webhook_secret,
)
from app.core.config import Settings

SECRET = "s" * 40


def test_secret_is_stored_as_hash_and_verified_in_constant_time():
    stored = hash_webhook_secret(SECRET)
    assert stored.startswith("sha256:") and SECRET not in stored
    assert verify_webhook_secret(SECRET, stored)
    assert not verify_webhook_secret("x" * 40, stored)
    assert not verify_webhook_secret(None, stored)
    assert not verify_webhook_secret(SECRET, None)
    assert not verify_webhook_secret(SECRET, "plain-text-secret")


@pytest.mark.parametrize("value", ["clinica_norte_bot", "MediBot1"])
def test_valid_bot_identifiers(value):
    assert is_valid_bot_identifier(value)


@pytest.mark.parametrize("value", ["../etc/passwd", "a/b", "abc", "1startsdigit", "with space", "x" * 65])
def test_invalid_bot_identifiers_are_rejected(value):
    assert not is_valid_bot_identifier(value)


def test_token_is_read_from_its_own_file_and_never_by_path_tricks(tmp_path):
    (tmp_path / "clinica_norte_bot").write_text("123:abc\n")
    (tmp_path.parent / "outside_bot").write_text("leak")
    assert read_bot_token(str(tmp_path), "clinica_norte_bot") == "123:abc"
    assert read_bot_token(str(tmp_path), "../outside_bot") is None
    assert read_bot_token(str(tmp_path), "missing_bot") is None
    assert read_bot_token(None, "clinica_norte_bot") is None


def test_legacy_bot_keeps_env_token_and_other_bots_use_files(tmp_path):
    (tmp_path / "otro_tenant_bot").write_text("999:zzz")
    settings = Settings(
        telegram_bot_identifier="legacy_bot", telegram_bot_token="111:legacy",
        telegram_tokens_dir=str(tmp_path),
    )
    assert bot_token_for(settings, None) == "111:legacy"
    assert bot_token_for(settings, "legacy_bot") == "111:legacy"
    assert bot_token_for(settings, "otro_tenant_bot") == "999:zzz"
    assert bot_token_for(settings, "unknown_bot") is None
