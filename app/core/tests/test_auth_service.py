from __future__ import annotations

from core.services.audit import redact_metadata
from core.services.auth import (
    hash_password,
    hash_secret,
    normalize_email,
    verify_password,
)
from libshared.schemas import ManualTradeCreate
from pydantic import ValidationError


def test_normalize_email_trims_and_lowercases() -> None:
    assert normalize_email("  OShki@Example.COM ") == "oshki@example.com"


def test_hash_secret_is_stable_for_same_value() -> None:
    assert hash_secret("token-123") == hash_secret("token-123")
    assert hash_secret("token-123") != hash_secret("token-456")


def test_password_hash_verifies_expected_password() -> None:
    password_hash = hash_password("super-secret-pass")

    assert verify_password("super-secret-pass", password_hash) is True
    assert verify_password("wrong-pass", password_hash) is False


def test_audit_metadata_redacts_secrets() -> None:
    redacted = redact_metadata(
        {"password": "hunter2", "nested": {"authorization": "Bearer secret"}, "ticker": "AMD"}
    )
    assert redacted["password"] == "[REDACTED]"
    assert redacted["nested"]["authorization"] == "[REDACTED]"
    assert redacted["ticker"] == "AMD"


def test_manual_trade_rejects_invalid_numeric_payload() -> None:
    try:
        ManualTradeCreate.model_validate(
            {
                "ticker": "AMD",
                "action": "BUY",
                "quantity": 0,
                "price": -1,
                "broker": "XTB",
            }
        )
    except ValidationError:
        return
    raise AssertionError("Invalid trade payload was accepted")
