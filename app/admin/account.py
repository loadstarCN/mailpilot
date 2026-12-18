from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from ..db.session import get_db
from ..models.admin import Admin
from ..services import admin_service
from . import search
from .deps import get_current_admin, session_manager
from .ui import render, templates

router = APIRouter(prefix="/account")


@router.get("/change-password", response_class=HTMLResponse)
async def change_password_page(
    request: Request,
    admin: Admin = Depends(get_current_admin),
):
    return render(request, "account/change_password.html", admin)


@router.post("/change-password")
async def change_password_submit(
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: Admin = Depends(get_current_admin),
):
    form = await request.form()
    old_password = form.get("old_password", "")
    new_password = form.get("new_password", "")
    confirm_password = form.get("confirm_password", "")

    if not isinstance(old_password, str) or new_password != confirm_password:
        return templates.TemplateResponse(
            request,
            "account/change_password.html",
            {
                "admin": admin,
                "error": "两次输入的新密码不一致",
            },
        )

    success, message = await admin_service.change_password(db, admin.id, old_password, new_password)

    if not success:
        return templates.TemplateResponse(
            request,
            "account/change_password.html",
            {
                "admin": admin,
                "error": message,
            },
        )

    search.forget(request)
    response = RedirectResponse(url="/admin/login", status_code=303)
    response.delete_cookie(session_manager.cookie_name, path="/admin")
    return response
