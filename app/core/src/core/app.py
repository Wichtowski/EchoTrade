"""EchoCore FastAPI application."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from libdb.models import AutomationRun
from libdb.session import get_session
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

@asynccontextmanager
async def lifespan(_: FastAPI):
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
app.include_router(
    positions.router, prefix="/positions", tags=["positions"], dependencies=protected_dependencies
)
app.include_router(
    trades.router, prefix="/trades", tags=["trades"], dependencies=protected_dependencies
)
app.include_router(
    investment_plans.router,
    prefix="/investment-plans",
    tags=["investment-plans"],
    dependencies=protected_dependencies,
)
app.include_router(
    portfolio.router, prefix="/portfolio", tags=["portfolio"], dependencies=protected_dependencies
)
app.include_router(
    market.router, prefix="/market", tags=["market"], dependencies=protected_dependencies
)
app.include_router(
    reviews.router, prefix="/reviews", tags=["reviews"], dependencies=protected_dependencies
)
app.include_router(trading.router, tags=["trading"], dependencies=protected_dependencies)
app.include_router(automation.router, tags=["automation"], dependencies=protected_dependencies)
app.include_router(audit.router, tags=["audit"], dependencies=protected_dependencies)
app.include_router(export.router, tags=["exports"], dependencies=protected_dependencies)


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok", "version": settings.app_version}


@app.get("/metrics")
async def metrics(session: AsyncSession = Depends(get_session)) -> dict[str, object]:
    queued = await session.scalar(
        select(func.count()).select_from(AutomationRun).where(AutomationRun.status == "queued")
    )
    running = await session.scalar(
        select(func.count()).select_from(AutomationRun).where(AutomationRun.status == "running")
    )
    failed = await session.scalar(
        select(func.count())
        .select_from(AutomationRun)
        .where(AutomationRun.status.in_(["failed", "dead_letter"]))
    )
    return {
        "echotrade_automation_queued": queued or 0,
        "echotrade_automation_running": running or 0,
        "echotrade_automation_failed": failed or 0,
        "echotrade_version_info": {"version": settings.app_version},
    }


@app.get("/health/ready")
async def readiness(session: AsyncSession = Depends(get_session)) -> dict[str, object]:
    """Check database connectivity and report queued automation work."""
    try:
        await session.execute(text("SELECT 1"))
        queued = await session.scalar(
            select(func.count()).select_from(AutomationRun).where(AutomationRun.status == "queued")
        )
        running = await session.scalar(
            select(func.count()).select_from(AutomationRun).where(AutomationRun.status == "running")
        )
        failed = await session.scalar(
            select(func.count())
            .select_from(AutomationRun)
            .where(AutomationRun.status.in_(["failed", "dead_letter"]))
        )
        unsent = await session.scalar(
            select(func.count())
            .select_from(AutomationRun)
            .where(
                AutomationRun.status.in_(["failed", "dead_letter"]),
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
