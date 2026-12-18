import uuid

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.outbound import InvalidDestination
from ..db.session import get_db
from ..models.admin import Admin
from ..models.smtp_config import SmtpConfig
from ..schemas.smtp_config import SmtpConfigCreate, SmtpConfigUpdate
from ..services import project_service, smtp_service
from .confirm import confirm_action
from .deps import get_current_admin
from .ui import ProjectFilter, form_errors, redirect, render, selected_project, submitted_project

router = APIRouter(prefix="/smtp-configs")
LIST = "/admin/smtp-configs"


def _values(form, creating):
    # 仅回填允许展示的输入。兼容原有两个复选框提交的请求。
    transport = form.get("transport")
    if transport is None:
        transport = "ssl" if "use_ssl" in form else "tls" if "use_tls" in form else "plain"
    return {
        "project_id": form.get("project_id", ""),
        "name": form.get("name") or None,
        "host": form.get("host", ""),
        "port": form.get("port", 587),
        "username": form.get("username", ""),
        "use_tls": transport == "tls",
        "use_ssl": transport == "ssl",
        "from_email": form.get("from_email", ""),
        "from_name": form.get("from_name") or None,
        "max_per_hour": form.get("max_per_hour", 100),
        "max_per_day": str(form.get("max_per_day") or "").strip() or None,
        "is_default": "is_default" in form,
        "is_active": creating or "is_active" in form,
    }


@router.get("", response_class=HTMLResponse)
async def smtp_config_list(
    request: Request,
    project_id: ProjectFilter = None,
    db: AsyncSession = Depends(get_db),
    admin: Admin = Depends(get_current_admin),
):
    projects = await project_service.list_projects(db)
    if project_id:
        selected_project(projects, project_id)
    configs = await smtp_service.list_smtp_configs(db, project_id or None)
    return render(
        request,
        "smtp_configs/list.html",
        admin,
        configs=configs,
        projects=projects,
        project_map={str(p.id): p.name for p in projects},
        selected_project_id=str(project_id or ""),
        filters={"project_id": project_id},
    )


@router.get("/create", response_class=HTMLResponse)
async def smtp_config_create_form(
    request: Request,
    project_id: ProjectFilter = None,
    db: AsyncSession = Depends(get_db),
    admin: Admin = Depends(get_current_admin),
):
    projects = await project_service.list_projects(db)
    values = {
        "project_id": selected_project(projects, project_id),
        "use_tls": True,
        "port": 587,
        "max_per_hour": 100,
        "is_active": True,
    }
    return _form(request, admin, projects, values)


def _form(request, admin, projects, values, config_id=None, errors=None, status=200):
    return render(
        request,
        "smtp_configs/form.html",
        admin,
        projects=projects,
        values=values,
        config_id=config_id,
        errors=errors or {},
        status_code=status,
        filters={"project_id": request.query_params.get("project_id")},
    )


@router.get("/{config_id}/edit", response_class=HTMLResponse)
async def smtp_config_edit_form(
    config_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: Admin = Depends(get_current_admin),
):
    config = await smtp_service.get_smtp_config(db, config_id)
    if not config:
        return RedirectResponse(url=LIST, status_code=303)
    projects = await project_service.list_projects(db)
    return _form(request, admin, projects, config, config_id)


async def _save(request, db, admin, config_id=None):
    form = await request.form()
    creating = config_id is None
    values = _values(form, creating)
    project_id = submitted_project(form)
    data = {key: value for key, value in values.items() if key != "project_id"}
    if creating or form.get("password"):
        data["password"] = form.get("password", "")
    if form.get("transport") not in (None, "tls", "ssl", "plain"):
        status, errors = 422, {"transport": "请选择有效的传输模式"}
    elif creating and not project_id:
        status, errors = 400, {"project_id": "请选择有效的项目"}
    else:
        try:
            if creating:
                fields = SmtpConfigCreate(**data)
                await smtp_service.create_smtp_config(db, project_id, **fields.model_dump())
            else:
                fields = SmtpConfigUpdate(**data)
                if not await smtp_service.update_smtp_config(
                    db,
                    config_id,
                    expected_revision=str(form.get("revision", "")),
                    **fields.changes(),
                ):
                    return redirect(request, "smtp-configs", "通道已删除", False)
            return redirect(request, "smtp-configs", "SMTP 配置已保存")
        except smtp_service.StaleConfig:
            status, errors = 409, {"form": "通道已更新。请复制需要保留的内容，再重新加载最新配置。"}
        except (ValidationError, InvalidDestination, IntegrityError) as exc:
            status, errors = await form_errors(db, admin, exc)
    if not creating:
        config = await smtp_service.get_smtp_config(db, config_id)
        if not config:
            return redirect(request, "smtp-configs", "通道已删除", False)
        values["project_id"] = str(config.project_id)
        values["revision"] = form.get("revision", "")
    projects = await project_service.list_projects(db)
    return _form(request, admin, projects, values, config_id, errors, status)


@router.post("/create")
async def smtp_config_create_submit(
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: Admin = Depends(get_current_admin),
):
    return await _save(request, db, admin)


@router.post("/{config_id}/edit")
async def smtp_config_edit_submit(
    config_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: Admin = Depends(get_current_admin),
):
    return await _save(request, db, admin, config_id)


@router.post("/{config_id}/delete")
async def smtp_config_delete(
    config_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: Admin = Depends(get_current_admin),
):
    config = await db.get(SmtpConfig, config_id, with_for_update=True)
    if not config:
        raise HTTPException(404, "通道不存在")
    warning = "项目将失去默认通道。" if config.is_default else ""
    confirmation = await confirm_action(
        request,
        admin,
        label="删除",
        back=LIST,
        version=config.revision,
        message=f"确定删除通道「{config.name or config.host}」？{warning}已绑定到此通道的任务不会自动改走其他通道。",
    )
    if confirmation:
        return confirmation
    if not await smtp_service.delete_smtp_config(db, config_id):
        raise HTTPException(409, "通道仍有在途任务，请先停用并等待投递结束")
    return redirect(request, "smtp-configs", "SMTP 配置已删除")


@router.post("/{config_id}/test")
async def smtp_config_test(
    config_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: Admin = Depends(get_current_admin),
):
    success, message = await smtp_service.test_connection(db, config_id)
    return redirect(request, "smtp-configs", message, success)
