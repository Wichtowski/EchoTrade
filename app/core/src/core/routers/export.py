from __future__ import annotations

import csv
import io
import json
from datetime import datetime

from fastapi import APIRouter, Query
from fastapi.responses import StreamingResponse
from libdb.models import ManualTrade, PortfolioSnapshot, Position, TradeProposal
from sqlalchemy import select

from core.routers.trading_dependencies import OwnerIdDependency, SessionDependency

router = APIRouter()


def _csv_response(filename: str, rows: list[dict]) -> StreamingResponse:
    output = io.StringIO()
    fieldnames = sorted({key for row in rows for key in row})
    writer = csv.DictWriter(output, fieldnames=fieldnames)
    writer.writeheader()
    writer.writerows(rows)
    output.seek(0)
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/exports/{dataset}")
async def export_data(
    dataset: str,
    session: SessionDependency,
    user_id: OwnerIdDependency,
    format: str = Query(default="json", pattern="^(json|csv)$"),
):
    if dataset == "positions":
        result = await session.execute(select(Position).where(Position.user_id == user_id))
        rows = [
            {key: getattr(row, key) for key in (
                "id", "account_type", "ticker", "quantity", "average_price", "broker",
                "currency", "exchange", "sector", "thesis", "opened_at", "created_at",
            )}
            for row in result.scalars().all()
        ]
    elif dataset == "trades":
        result = await session.execute(select(ManualTrade).where(ManualTrade.user_id == user_id))
        rows = [
            {key: getattr(row, key) for key in (
                "id", "account_type", "ticker", "action", "quantity", "price", "broker",
                "currency", "exchange", "fees", "sector", "thesis", "notes", "executed_at",
            )}
            for row in result.scalars().all()
        ]
    elif dataset == "snapshots":
        result = await session.execute(select(PortfolioSnapshot).where(PortfolioSnapshot.user_id == user_id))
        rows = [
            {
                "id": row.id,
                "account_type": row.account_type,
                "total_value": row.total_value,
                "currency": row.currency,
                "allocation": row.allocation,
                "risk_summary": row.risk_summary,
                "created_at": row.created_at,
            }
            for row in result.scalars().all()
        ]
    elif dataset == "proposals":
        result = await session.execute(select(TradeProposal).where(TradeProposal.user_id == user_id))
        rows = [
            {
                "id": row.id,
                "ticker": row.ticker,
                "action": row.action,
                "amount": row.amount,
                "currency": row.currency,
                "status": row.status,
                "created_at": row.created_at,
            }
            for row in result.scalars().all()
        ]
    else:
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail="Unknown export dataset")

    def normalize(value):
        if isinstance(value, datetime):
            return value.isoformat()
        if isinstance(value, (dict, list)):
            return json.dumps(value, default=str)
        return str(value) if value is not None else ""

    normalized = [{key: normalize(value) for key, value in row.items()} for row in rows]
    if format == "csv":
        return _csv_response(f"echotrade-{dataset}.csv", normalized)
    return StreamingResponse(
        iter([json.dumps(normalized, ensure_ascii=False, indent=2)]),
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="echotrade-{dataset}.json"'},
    )
