import secrets
import time
from collections import OrderedDict, deque

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import settings
from ..db.session import get_db
from ..services import admin_service
from . import search
from .deps import password_stamp, session_manager
from .ui import templates

router = APIRouter()


# 单进程部署。限制失败来源总数，防止错误登录记录无界增长。
_attempts: OrderedDict[str, deque[float]] = OrderedDict()


def clear_attempts(peer: str) -> None:
    _attempts.pop(peer, None)


def _allow_login(peer: str) -> bool:
    now = time.monotonic()
    attempts = _attempts.setdefault(peer, deque())
    _attempts.move_to_end(peer)
    if len(_attempts) > 4096:
        _attempts.popitem(last=False)
    while attempts and attempts[0] <= now - 60:
        attempts.popleft()
    if len(attempts) >= 10:
        return False
    attempts.append(now)
    return True


@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    return templates.TemplateResponse(request, "auth/login.html")


@router.post("/login")
async def login_submit(request: Request, db: AsyncSession = Depends(get_db)):
    peer = request.client.host if request.client else "unknown"
    if not _allow_login(peer):
        return templates.TemplateResponse(
            request,
            "auth/login.html",
            {"error": "操作过于频繁，请稍后重试"},
            status_code=429,
            headers={"Retry-After": "60"},
        )
    form = await request.form()
    username = form.get("username", "")
    password = form.get("password", "")

    if not isinstance(username, str) or not isinstance(password, str):
        return HTMLResponse("登录信息无效", status_code=400)
    admin = await admin_service.authenticate(db, username, password)
    if not admin:
        return templates.TemplateResponse(
            request,
            "auth/login.html",
            {"error": "用户名或密码错误", "username": username[:50]},
        )

    response = RedirectResponse(url="/admin/dashboard", status_code=303)
    clear_attempts(peer)
    token = session_manager.create_session(
        {
            "admin_id": str(admin.id),
            "stamp": password_stamp(admin),
            "sid": secrets.token_urlsafe(18),
        }
    )
    response.set_cookie(
        session_manager.cookie_name,
        token,
        max_age=settings.session_max_age,
        httponly=True,
        secure=True,
        samesite="strict",
        path="/admin",
    )
    return response


@router.post("/logout")
async def logout(request: Request):
    search.forget(request)
    response = RedirectResponse(url="/admin/login", status_code=303)
    response.delete_cookie(session_manager.cookie_name, path="/admin")
    return response
