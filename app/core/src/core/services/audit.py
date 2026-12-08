from __future__ import annotations

import re
from typing import Any
from uuid import UUID

from libdb.models import TradingAuditEvent
from sqlalchemy.ext.asyncio import AsyncSession

SECRET_PATTERN = re.compile(r"(token|secret|password|authorization|api[_-]?key)", re.I)


def redact_metadata(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: "[REDACTED]" if SECRET_PATTERN.search(str(key)) else redact_metadata(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact_metadata(item) for item in value]
    if isinstance(value, str) and re.search(r"https?://", value):
        return re.sub(r"https?://[^/\s]+", "https://[REDACTED]", value)
    return value


def record_audit(
    session: AsyncSession,
    *,
    user_id: UUID,
    event_type: str,
    result: str,
    proposal_id: UUID | None = None,
    trade_id: UUID | None = None,
    metadata: dict[str, Any] | None = None,
) -> TradingAuditEvent:
    event = TradingAuditEvent(
        user_id=user_id,
        actor_user_id=user_id,
        proposal_id=proposal_id,
        trade_id=trade_id,
        event_type=event_type,
        result=result,
        event_metadata=redact_metadata(metadata or {}),
    )
    session.add(event)
    return event
