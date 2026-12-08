from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from fastapi import APIRouter, HTTPException
from libdb.models import AutomationRun
from libshared.schemas import AISettingsOut, AISettingsUpdate, AutomationRunOut
from sqlalchemy import select

from core.routers.trading_dependencies import OwnerIdDependency, SessionDependency, UserIdDependency
from core.services.ai import get_ai_settings, serialize_settings
from core.services.jobs import enqueue

router = APIRouter()


@router.post("/automation/runs/{run_id}/replay", response_model=AutomationRunOut)
async def replay_run(
    run_id: UUID,
    session: SessionDependency,
    user_id: OwnerIdDependency,
) -> AutomationRun:
    run = await session.get(AutomationRun, run_id)
    if run is None or run.user_id != user_id:
        raise HTTPException(status_code=404, detail="Automation run not found")
    if run.status not in {"failed", "cancelled", "dead_letter"}:
        raise HTTPException(status_code=409, detail="Only failed, cancelled, or dead-letter jobs can be replayed")
    run.status = "queued"
    run.attempts = 0
    run.error = None
    run.notification_sent = False
    run.available_at = datetime.now(UTC).replace(tzinfo=None)
    incident_payload = dict(run.payload or {})
    incident_payload.pop("incident", None)
    run.payload = incident_payload or None
    await session.commit()
    await session.refresh(run)
    return run


@router.get("/ai/settings", response_model=AISettingsOut)
async def ai_settings(session: SessionDependency, user_id: UserIdDependency):
    config = await get_ai_settings(session, user_id)
    result = serialize_settings(config)
    await session.commit()
    return result


@router.put("/ai/settings", response_model=AISettingsOut)
async def update_ai_settings(
    data: AISettingsUpdate, session: SessionDependency, user_id: OwnerIdDependency
):
    config = await get_ai_settings(session, user_id)
    for key, value in data.model_dump().items():
        setattr(config, key, value)
    await session.commit()
    return serialize_settings(config)


@router.post("/ai/commentary", response_model=AutomationRunOut, status_code=202)
async def commentary(session: SessionDependency, user_id: OwnerIdDependency):
    return await enqueue(session, "commentary", user_id)


@router.post("/ai/proposal", response_model=AutomationRunOut, status_code=202)
async def proposal(session: SessionDependency, user_id: OwnerIdDependency):
    return await enqueue(session, "proposal", user_id)


@router.get("/automation/runs", response_model=list[AutomationRunOut])
async def runs(session: SessionDependency, user_id: UserIdDependency):
    return list(
        (
            await session.scalars(
                select(AutomationRun)
                .where(AutomationRun.user_id == user_id)
                .order_by(AutomationRun.created_at.desc())
                .limit(50)
            )
        ).all()
    )
