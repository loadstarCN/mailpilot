import json
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from ..db.session import get_db
from ..email_renderer.render import InvalidTemplate, template_fields
from ..models.admin import Admin
from ..models.email_template import EmailTemplate
from ..schemas.template import TemplateCreate
from ..services import project_service, template_service
from .confirm import confirm_action
from .deps import get_current_admin
from .ui import (
    ProjectFilter,
    form_errors,
    input_errors,
    redirect,
    render,
    selected_project,
    submitted_project,
)

router = APIRouter(prefix="/templates")


def _template_fields(form):
    return {
        "name": form.get("name", ""),
        "subject": form.get("subject", ""),
        "body_html": form.get("body_html", ""),
        "body_text": form.get("body_text") or None,
        "description": form.get("description") or None,
    }


@router.get("", response_class=HTMLResponse)
async def template_list(
    request: Request,
    project_id: ProjectFilter = None,
    page: int = Query(1, ge=1, le=1_000_000_000),
    db: AsyncSession = Depends(get_db),
    admin: Admin = Depends(get_current_admin),
):
    projects = await project_service.list_projects(db)
    if project_id:
        selected_project(projects, project_id)
    tpls, total = await template_service.template_summaries(db, project_id or None, page)
    return render(
        request,
        "email_templates/list.html",
        admin,
        templates_list=tpls,
        projects=projects,
        project_map={str(p.id): p.name for p in projects},
        selected_project_id=str(project_id or ""),
        page=page,
        total=total,
        total_pages=(total + 19) // 20,
        filters={"project_id": project_id, "page": page if page > 1 else None},
    )


def _form(request, admin, projects, values, template_id=None, errors=None, status=200):
    return render(
        request,
        "email_templates/form.html",
        admin,
        projects=projects,
        values=values,
        template_id=template_id,
        errors=errors or {},
        status_code=status,
        filters={k: request.query_params.get(k) for k in ("project_id", "page")},
    )


@router.get("/create", response_class=HTMLResponse)
async def template_create_form(
    request: Request,
    project_id: ProjectFilter = None,
    db: AsyncSession = Depends(get_db),
    admin: Admin = Depends(get_current_admin),
):
    projects = await project_service.list_projects(db)
    return _form(request, admin, projects, {"project_id": selected_project(projects, project_id)})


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
    return _form(request, admin, projects, tpl, template_id)


async def _save(request, db, admin, template_id=None):
    form = await request.form()
    project_id = submitted_project(form)
    fields = _template_fields(form)
    if not template_id and not project_id:
        status, errors = 400, {"project_id": "请选择有效的项目"}
    else:
        try:
            data = TemplateCreate(**fields).model_dump(exclude={"variables", "is_active"})
            if template_id:
                saved = await template_service.update_template(
                    db, template_id, **data, is_active="is_active" in form
                )
                if not saved:
                    return redirect(request, "templates", "模板已删除", False)
            else:
                await template_service.create_template(db, project_id, **data)
            return redirect(request, "templates", "模板已保存")
        except (ValidationError, IntegrityError) as exc:
            status, errors = await form_errors(db, admin, exc)
    if template_id:
        current = await template_service.get_template(db, template_id)
        if not current:
            return redirect(request, "templates", "模板已删除", False)
        project_id = current.project_id
    projects = await project_service.list_projects(db)
    fields.update(project_id=str(project_id or ""), is_active="is_active" in form)
    # 仅在当前错误响应中回填，不进入模板字段、日志或持久化存储。
    example = form.get("example_vars", "{}")
    if isinstance(example, str) and len(example) <= 65536:
        fields["example_vars"] = example
    return _form(request, admin, projects, fields, template_id, errors, status)


@router.post("/create")
async def template_create_submit(
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: Admin = Depends(get_current_admin),
):
    return await _save(request, db, admin)


@router.post("/{template_id}/edit")
async def template_edit_submit(
    template_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: Admin = Depends(get_current_admin),
):
    return await _save(request, db, admin, template_id)


@router.post("/{template_id}/delete")
async def template_delete(
    template_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: Admin = Depends(get_current_admin),
):
    template = await db.get(
        EmailTemplate,
        template_id,
        with_for_update=True,
        options=(load_only(EmailTemplate.name, EmailTemplate.updated_at),),
    )
    if not template:
        raise HTTPException(404, "模板不存在")
    confirmation = await confirm_action(
        request,
        admin,
        label="删除",
        back="/admin/templates",
        version=template.updated_at,
        message=f"确定删除模板「{template.name}」？后续将无法通过该名称发送。",
    )
    if confirmation:
        return confirmation
    deleted = await template_service.delete_template(db, template_id)
    return redirect(request, "templates", "模板已删除" if deleted else "模板不存在", deleted)


@router.post("/preview-draft")
async def preview_draft(request: Request, admin: Admin = Depends(get_current_admin)):
    form = await request.form()
    try:
        variables = json.loads(form.get("variables") or "{}")
        if not isinstance(variables, dict):
            raise ValueError
    except (ValueError, TypeError, RecursionError):
        return JSONResponse({"error": "请使用 JSON 对象填写示例变量"}, status_code=422)
    fields = _template_fields(form)
    fields["name"] = "preview"
    missing = []
    try:
        tpl = TemplateCreate(**fields)
        names = template_fields(tpl.subject, tpl.body_html, tpl.body_text)
        missing = [key for key in names if key not in variables]
        subject, html, plain = template_service.render_preview(
            tpl.subject, tpl.body_html, tpl.body_text, variables
        )
    except ValidationError as exc:
        return JSONResponse({"error": "，".join(input_errors(exc).values())}, status_code=422)
    except InvalidTemplate as exc:
        return JSONResponse({"error": str(exc), "missing": missing}, status_code=422)
    return {"subject": subject, "body_html": html, "body_text": plain, "missing": missing}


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
