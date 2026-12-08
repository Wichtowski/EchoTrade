"""EchoCore FastAPI application."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from libdb.models import AutomationRun, Base
from libdb.session import engine, get_session
from libshared.config import settings
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from core.routers import (
    audit,
    auth,
    automation,
    export,
    investment_plans,
    market,
    portfolio,
    positions,
    reviews,
    trades,
    trading,
)
from core.services.auth import require_app_access_dependency


async def run_startup_repairs() -> None:
    # Deprecated: migrations are owned by Alembic. Kept only for a temporary compatibility check.
    statements = [
        "ALTER TABLE positions ADD COLUMN IF NOT EXISTS opened_at TIMESTAMP",
        "ALTER TABLE positions ADD COLUMN IF NOT EXISTS broker TEXT NOT NULL DEFAULT 'XTB'",
        "ALTER TABLE positions ADD COLUMN IF NOT EXISTS exchange TEXT NOT NULL DEFAULT 'XNYS'",
        "ALTER TABLE positions ADD COLUMN IF NOT EXISTS user_id UUID",
        "ALTER TABLE manual_trades ADD COLUMN IF NOT EXISTS broker TEXT NOT NULL DEFAULT 'XTB'",
        "ALTER TABLE manual_trades ADD COLUMN IF NOT EXISTS user_id UUID",
        "ALTER TABLE investment_plans ADD COLUMN IF NOT EXISTS user_id UUID",
        "ALTER TABLE investment_plan_targets ADD COLUMN IF NOT EXISTS currency TEXT NOT NULL DEFAULT 'PLN'",
        "ALTER TABLE investment_plan_targets ADD COLUMN IF NOT EXISTS composition_sectors JSONB",
        "ALTER TABLE portfolio_snapshots ADD COLUMN IF NOT EXISTS user_id UUID",
        "ALTER TABLE weekly_reviews ADD COLUMN IF NOT EXISTS user_id UUID",
        "ALTER TABLE opportunity_scans ADD COLUMN IF NOT EXISTS user_id UUID",
        "ALTER TABLE trading_budgets ADD COLUMN IF NOT EXISTS user_id UUID",
        "ALTER TABLE trading_budgets ADD COLUMN IF NOT EXISTS account_type TEXT NOT NULL DEFAULT 'experimental'",
        "ALTER TABLE trading_budgets ADD COLUMN IF NOT EXISTS paper_account_id UUID REFERENCES paper_accounts(user_id)",
        "ALTER TABLE agent_decisions ADD COLUMN IF NOT EXISTS user_id UUID",
        "ALTER TABLE trade_proposals ADD COLUMN IF NOT EXISTS user_id UUID",
        "ALTER TABLE trade_proposals ADD COLUMN IF NOT EXISTS account_type TEXT NOT NULL DEFAULT 'experimental'",
        "ALTER TABLE trade_proposals ADD COLUMN IF NOT EXISTS sources JSONB",
        "ALTER TABLE trade_proposals ADD COLUMN IF NOT EXISTS time_horizon TEXT NOT NULL DEFAULT 'medium_term'",
        "ALTER TABLE risk_checks ADD COLUMN IF NOT EXISTS user_id UUID",
        "ALTER TABLE executed_trades ADD COLUMN IF NOT EXISTS user_id UUID",
        "ALTER TABLE post_trade_reviews ADD COLUMN IF NOT EXISTS user_id UUID",
        "ALTER TABLE post_trade_reviews ADD COLUMN IF NOT EXISTS assessment TEXT",
        "ALTER TABLE risk_rules ADD COLUMN IF NOT EXISTS user_id UUID",
        "ALTER TABLE executed_trades ADD COLUMN IF NOT EXISTS paper_account_id UUID REFERENCES paper_accounts(user_id)",
        "ALTER TABLE executed_trades ADD COLUMN IF NOT EXISTS paper_sequence INTEGER",
        "CREATE UNIQUE INDEX IF NOT EXISTS paper_fill_proposal_unique ON executed_trades(proposal_id) WHERE paper_account_id IS NOT NULL",
        "CREATE UNIQUE INDEX IF NOT EXISTS paper_fill_sequence_unique ON executed_trades(paper_account_id, paper_sequence) WHERE paper_account_id IS NOT NULL",
        "CREATE UNIQUE INDEX IF NOT EXISTS automation_run_period_unique ON automation_runs(user_id, kind, period)",
    ]
    async with engine.begin() as connection:
        for statement in statements:
            await connection.execute(text(statement))


@asynccontextmanager
async def lifespan(_: FastAPI):
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    from core.services.jobs import background_loop

    task = asyncio.create_task(background_loop()) if settings.background_jobs_enabled else None
    try:
        yield
    finally:
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


app = FastAPI(
    title="EchoCore",
    version="0.1.0",
    description="EchoTrade backend API",
    lifespan=lifespan,
)

app.add_middleware(ProxyHeadersMiddleware, trusted_hosts="*")

app.add_middleware(
    CORSMiddleware,
    allow_origins=[origin.strip() for origin in settings.cors_origins.split(",") if origin.strip()],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def correlation_middleware(request: Request, call_next):
    import json
    import logging
    import time
    import uuid

    correlation_id = request.headers.get("x-correlation-id") or str(uuid.uuid4())
    started = time.monotonic()
    response = await call_next(request)
    response.headers["x-correlation-id"] = correlation_id
    logging.getLogger("echotrade.http").info(
        json.dumps(
            {
                "event": "http_request",
                "correlation_id": correlation_id,
                "method": request.method,
                "path": request.url.path,
                "status": response.status_code,
                "duration_ms": round((time.monotonic() - started) * 1000, 2),
            }
        )
    )
    return response

protected_dependencies = [Depends(require_app_access_dependency)]

app.include_router(auth.router, prefix="/auth", tags=["auth"])
app.include_router(positions.router, prefix="/positions", tags=["positions"], dependencies=protected_dependencies)
app.include_router(trades.router, prefix="/trades", tags=["trades"], dependencies=protected_dependencies)
app.include_router(
    investment_plans.router,
    prefix="/investment-plans",
    tags=["investment-plans"],
    dependencies=protected_dependencies,
)
app.include_router(portfolio.router, prefix="/portfolio", tags=["portfolio"], dependencies=protected_dependencies)
app.include_router(market.router, prefix="/market", tags=["market"], dependencies=protected_dependencies)
app.include_router(reviews.router, prefix="/reviews", tags=["reviews"], dependencies=protected_dependencies)
app.include_router(trading.router, tags=["trading"], dependencies=protected_dependencies)
app.include_router(automation.router, tags=["automation"], dependencies=protected_dependencies)
app.include_router(audit.router, tags=["audit"], dependencies=protected_dependencies)
app.include_router(export.router, tags=["exports"], dependencies=protected_dependencies)


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok", "version": settings.app_version}


@app.get("/health/ready")
async def readiness(session: AsyncSession = Depends(get_session)) -> dict[str, object]:
    """Check database connectivity and report queued automation work."""
    try:
        await session.execute(text("SELECT 1"))
        queued = await session.scalar(
            select(func.count())
            .select_from(AutomationRun)
            .where(AutomationRun.status == "queued")
        )
        running = await session.scalar(
            select(func.count())
            .select_from(AutomationRun)
            .where(AutomationRun.status == "running")
        )
        failed = await session.scalar(
            select(func.count())
            .select_from(AutomationRun)
            .where(AutomationRun.status == "failed")
        )
        unsent = await session.scalar(
            select(func.count())
            .select_from(AutomationRun)
            .where(
                AutomationRun.status == "failed",
                AutomationRun.notification_sent.is_(False),
            )
        )
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail={"status": "not_ready", "database": "unavailable"},
        ) from exc
    return {
        "status": "ready",
        "database": "connected",
        "jobs": {
            "queued": queued or 0,
            "running": running or 0,
            "failed": failed or 0,
            "failed_alerts_pending": unsent or 0,
        },
        "version": settings.app_version,
    }
