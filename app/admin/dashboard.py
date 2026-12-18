from datetime import timedelta
from typing import Literal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import session
from ..db.session import get_db
from ..models.admin import Admin
from ..services import stats_service
from .deps import get_current_admin
from .ui import render

router = APIRouter()
PERIOD_NAMES = {"today": "今日", "week": "本周", "month": "本月"}


@router.get("/dashboard", response_class=HTMLResponse)
async def dashboard(
    request: Request,
    period: Literal["today", "week", "month"] = "today",
    db: AsyncSession = Depends(get_db),
    admin: Admin = Depends(get_current_admin),
):
    data = await stats_service.dashboard_snapshot(db, period)
    today = data["updated"].astimezone(session.display_zone).date()
    start = {
        "today": today,
        "week": today - timedelta(days=today.weekday()),
        "month": today.replace(day=1),
    }
    return render(
        request,
        "dashboard/index.html",
        admin,
        **data,
        period=period,
        periods=PERIOD_NAMES,
        start=start[period].isoformat(),
        end=today.isoformat(),
    )
