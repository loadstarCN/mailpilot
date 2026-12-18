import asyncio

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.project import Project
from ..schemas.stats import HealthResponse, OverviewResponse, PeriodStats
from ..services import stats_service
from ..worker.state import worker_state
from .deps import get_current_project, get_db

router = APIRouter(tags=["stats"])


@router.get("/stats", response_model=OverviewResponse)
async def get_stats(
    db: AsyncSession = Depends(get_db),
    project: Project = Depends(get_current_project),
):
    data = await stats_service.get_overview(db, project.id)
    return OverviewResponse(
        today=PeriodStats(**data["today"]),
        week=PeriodStats(**data["week"]),
        month=PeriodStats(**data["month"]),
    )


@router.get("/health", response_model=HealthResponse)
async def health_check():
    return HealthResponse(status="ok")


@router.get("/ready", response_model=HealthResponse)
async def readiness(db: AsyncSession = Depends(get_db)):
    if not worker_state.poll_healthy:
        raise HTTPException(503, "Worker 暂未就绪")
    callbacks = worker_state.callbacks
    if callbacks is None or not callbacks.healthy:
        raise HTTPException(503, "回调调度暂未就绪")
    try:
        async with asyncio.timeout(2):
            await db.execute(text("SELECT 1"))
    except Exception:
        raise HTTPException(503, "数据库暂未就绪") from None
    return HealthResponse(status="ok")
