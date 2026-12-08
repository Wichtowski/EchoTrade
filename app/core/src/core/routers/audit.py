from __future__ import annotations

from fastapi import APIRouter
from libdb.models import TradingAuditEvent
from sqlalchemy import select

from core.routers.trading_dependencies import OwnerIdDependency, SessionDependency

router = APIRouter()


@router.get("/audit/trading")
async def list_trading_audit(
    session: SessionDependency,
    user_id: OwnerIdDependency,
) -> list[dict]:
    result = await session.execute(
        select(TradingAuditEvent)
        .where(TradingAuditEvent.user_id == user_id)
        .order_by(TradingAuditEvent.created_at.desc())
        .limit(200)
    )
    return [
        {
            "id": str(event.id),
            "proposal_id": str(event.proposal_id) if event.proposal_id else None,
            "trade_id": str(event.trade_id) if event.trade_id else None,
            "event_type": event.event_type,
            "result": event.result,
            "metadata": event.event_metadata,
            "created_at": event.created_at.isoformat(),
        }
        for event in result.scalars().all()
    ]
