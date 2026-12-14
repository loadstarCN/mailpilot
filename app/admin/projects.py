import uuid

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.ext.asyncio import AsyncSession

from ..db.session import get_db
from ..models.admin import Admin
from ..schemas.project import ProjectCreate
from ..services import project_service
from .deps import get_current_admin, get_flash, set_flash

router = APIRouter(prefix="/projects")
templates = Jinja2Templates(directory="templates")


@router.get("", response_class=HTMLResponse)
async def project_list(
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: Admin = Depends(get_current_admin),
):
    projects = await project_service.list_projects(db)
    flash = get_flash(request)
    response = templates.TemplateResponse(
        request,
        "projects/list.html",
        {"admin": admin, "projects": projects, "flash": flash},
    )
    if flash:
        response.delete_cookie("mp_flash")
    return response


@router.get("/create", response_class=HTMLResponse)
async def project_create_form(request: Request, admin: Admin = Depends(get_current_admin)):
    return templates.TemplateResponse(
        request,
        "projects/form.html",
        {"admin": admin, "project": None},
    )


@router.post("/create")
async def project_create_submit(
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: Admin = Depends(get_current_admin),
):
    form = await request.form()
    await project_service.create_project(db, name=ProjectCreate(name=form.get("name", "")).name)
    response = RedirectResponse(url="/admin/projects", status_code=303)
    set_flash(response, "项目创建成功")
    return response


@router.get("/{project_id}/edit", response_class=HTMLResponse)
async def project_edit_form(
    project_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: Admin = Depends(get_current_admin),
):
    project = await project_service.get_project(db, project_id)
    if not project:
        return RedirectResponse(url="/admin/projects", status_code=303)
    return templates.TemplateResponse(
        request,
        "projects/form.html",
        {"admin": admin, "project": project},
    )


@router.post("/{project_id}/edit")
async def project_edit_submit(
    project_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: Admin = Depends(get_current_admin),
):
    form = await request.form()
    await project_service.update_project(
        db,
        project_id,
        name=ProjectCreate(name=form.get("name", "")).name,
        is_active="is_active" in form,
    )
    response = RedirectResponse(url="/admin/projects", status_code=303)
    set_flash(response, "项目更新成功")
    return response


@router.post("/{project_id}/delete")
async def project_delete(
    project_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: Admin = Depends(get_current_admin),
):
    await project_service.delete_project(db, project_id)
    response = RedirectResponse(url="/admin/projects", status_code=303)
    set_flash(response, "项目已删除")
    return response


@router.post("/{project_id}/regenerate-key")
async def project_regenerate_key(
    project_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: Admin = Depends(get_current_admin),
):
    await project_service.regenerate_api_key(db, project_id)
    response = RedirectResponse(url="/admin/projects", status_code=303)
    set_flash(response, "API Key 已重新生成")
    return response


@router.post("/{project_id}/sender-key")
async def change_sender_key(
    project_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: Admin = Depends(get_current_admin),
):
    project = await project_service.get_project(db, project_id)
    if not project:
        raise HTTPException(404, "项目不存在")
    action = (await request.form()).get("action")
    if action not in {"issue", "revoke"}:
        raise HTTPException(400, "无效操作")
    key = await project_service.change_sender_key(db, project, revoke=action == "revoke")
    if key is None:
        response = RedirectResponse(url="/admin/projects", status_code=303)
        set_flash(response, "已撤销发信密钥")
        return response
    return templates.TemplateResponse(
        request,
        "projects/sender_key.html",
        {"admin": admin, "project_name": project.name, "key": key},
        headers={"Cache-Control": "no-store"},
    )
