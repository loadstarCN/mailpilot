import json
import uuid

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.ext.asyncio import AsyncSession

from ..db.session import get_db
from ..models.admin import Admin
from ..schemas.template import TemplateCreate
from ..services import project_service, template_service
from .deps import get_current_admin, get_flash, set_flash

router = APIRouter(prefix="/templates")
templates = Jinja2Templates(directory="templates")


def _template_fields(form):
    return TemplateCreate(
        name=form.get("name", ""),
        subject=form.get("subject", ""),
        body_html=form.get("body_html", ""),
        body_text=form.get("body_text") or None,
        description=form.get("description") or None,
    ).model_dump(exclude={"variables", "is_active"})


@router.get("", response_class=HTMLResponse)
async def template_list(
    request: Request,
    project_id: str | None = None,
    db: AsyncSession = Depends(get_db),
    admin: Admin = Depends(get_current_admin),
):
    try:
        pid = uuid.UUID(project_id) if project_id else None
    except ValueError:
        pid = None
    tpls = await template_service.list_templates(db, pid)
    projects = await project_service.list_projects(db)
    project_map = {str(p.id): p.name for p in projects}
    flash = get_flash(request)
    response = templates.TemplateResponse(
        request,
        "email_templates/list.html",
        {
            "admin": admin,
            "templates_list": tpls,
            "projects": projects,
            "project_map": project_map,
            "selected_project_id": project_id,
            "flash": flash,
        },
    )
    if flash:
        response.delete_cookie("mp_flash")
    return response


@router.get("/create", response_class=HTMLResponse)
async def template_create_form(
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: Admin = Depends(get_current_admin),
):
    projects = await project_service.list_projects(db)
    return templates.TemplateResponse(
        request,
        "email_templates/form.html",
        {"admin": admin, "tpl": None, "projects": projects},
    )


@router.post("/create")
async def template_create_submit(
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: Admin = Depends(get_current_admin),
):
    form = await request.form()
    try:
        project_id = uuid.UUID(str(form["project_id"]))
    except (ValueError, KeyError):
        projects = await project_service.list_projects(db)
        return templates.TemplateResponse(
            request,
            "email_templates/form.html",
            {"admin": admin, "tpl": None, "projects": projects, "error": "请选择有效的项目"},
            status_code=400,
        )
    await template_service.create_template(db, project_id, **_template_fields(form))
    response = RedirectResponse(url="/admin/templates", status_code=303)
    set_flash(response, "模板创建成功")
    return response


@router.get("/{template_id}/edit", response_class=HTMLResponse)
async def template_edit_form(
    template_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: Admin = Depends(get_current_admin),
):
    tpl = await template_service.get_template(db, template_id)
    if not tpl:
        return RedirectResponse(url="/admin/templates", status_code=303)
    projects = await project_service.list_projects(db)
    return templates.TemplateResponse(
        request,
        "email_templates/form.html",
        {"admin": admin, "tpl": tpl, "projects": projects},
    )


@router.post("/{template_id}/edit")
async def template_edit_submit(
    template_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: Admin = Depends(get_current_admin),
):
    form = await request.form()
    await template_service.update_template(
        db, template_id, **_template_fields(form), is_active="is_active" in form
    )
    response = RedirectResponse(url="/admin/templates", status_code=303)
    set_flash(response, "模板更新成功")
    return response


@router.post("/{template_id}/delete")
async def template_delete(
    template_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: Admin = Depends(get_current_admin),
):
    await template_service.delete_template(db, template_id)
    response = RedirectResponse(url="/admin/templates", status_code=303)
    set_flash(response, "模板已删除")
    return response


@router.get("/{template_id}/preview", response_class=PlainTextResponse)
async def template_preview_raw(
    template_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: Admin = Depends(get_current_admin),
):
    """原始预览：保留 {{ }} 占位符，不做变量替换"""
    tpl = await template_service.get_template(db, template_id)
    if not tpl:
        return HTMLResponse("<p>模板不存在</p>", status_code=404)
    return PlainTextResponse(tpl.body_html)


@router.post("/{template_id}/preview")
async def template_preview(
    template_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: Admin = Depends(get_current_admin),
):
    tpl = await template_service.get_template(db, template_id)
    if not tpl:
        return HTMLResponse("<p>模板不存在</p>", status_code=404)
    form = await request.form()
    try:
        variables = json.loads(form.get("variables", "{}"))
        if not isinstance(variables, dict):
            raise ValueError
    except (ValueError, TypeError, RecursionError):
        return HTMLResponse("<p>变量 JSON 格式错误，请检查输入</p>", status_code=400)
    _, body_html, _ = template_service.render_preview(
        tpl.subject, tpl.body_html, tpl.body_text, variables
    )
    return PlainTextResponse(body_html)
