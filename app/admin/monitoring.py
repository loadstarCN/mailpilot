import asyncio
import json
import time
import uuid
from typing import Literal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import settings
from ..db import session as db_session
from ..db.session import get_db
from ..models.admin import Admin
from ..services import stats_service
from ..worker.events import event_bus
from ..worker.state import worker_state
from .deps import _RedirectToLogin, get_current_admin
from .ui import render

router = APIRouter(prefix="/monitoring")


@router.get("", response_class=HTMLResponse)
async def monitoring_page(
    request: Request,
    admin: Admin = Depends(get_current_admin),
):
    return render(request, "monitoring/index.html", admin)


@router.get("/sse")
async def monitoring_sse(
    request: Request,
    admin: Admin = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    # FastAPI 的流式响应可能在整个流关闭后才退出请求依赖。
    await db.close()

    async def event_stream():
        recheck_at = time.monotonic() + 30
        queue = await event_bus.subscribe()
        try:
            yield ": connected\n\n"
            while True:
                if await request.is_disconnected():
                    break
                if time.monotonic() >= recheck_at:
                    async with db_session.async_session_maker() as session:
                        try:
                            await get_current_admin(request, session)
                        except _RedirectToLogin:
                            break
                    recheck_at = time.monotonic() + 30
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=30.0)
                    data = json.dumps(
                        {
                            "task_id": event.task_id,
                            "project": event.project_name,
                            "to": event.to,
                            "subject": event.subject,
                            "status": event.status,
                            "error": event.error,
                            "timestamp": event.timestamp.isoformat(),
                        }
                    )
                    yield f"event: send_event\ndata: {data}\n\n"
                except asyncio.TimeoutError:
                    yield "event: heartbeat\ndata: \n\n"
        finally:
            await event_bus.unsubscribe(queue)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@router.get("/api/trend")
async def trend_api(
    period: Literal["day", "week", "month"] = "day",
    project_id: uuid.UUID | None = None,
    db: AsyncSession = Depends(get_db),
    admin: Admin = Depends(get_current_admin),
):
    trend, updated = await stats_service.trend_snapshot(db, period, project_id)
    return JSONResponse(trend, headers={"X-Snapshot-At": updated.isoformat()})


@router.get("/api/queue-depth")
async def queue_depth_api(
    db: AsyncSession = Depends(get_db),
    admin: Admin = Depends(get_current_admin),
):
    queue, updated = await stats_service.queue_snapshot(db)
    return JSONResponse(queue, headers={"X-Snapshot-At": updated.isoformat()})


@router.get("/api/worker-status")
async def worker_status_api(
    admin: Admin = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    health = worker_state.callbacks
    return {
        "callbacks": {
            "healthy": bool(health and health.healthy),
            "errors": health.errors if health else 0,
            "scan_age": health.age if health else None,
            "oldest_due": await stats_service.oldest_callback_delay(db),
        },
        "running": worker_state.running,
        "poll_healthy": worker_state.poll_healthy,
        "poll_age": worker_state.poll_age,
        "concurrency": settings.worker_concurrency,
        "active_tasks": worker_state.active_count,
        "uptime_seconds": round(worker_state.uptime_seconds, 1),
    }
