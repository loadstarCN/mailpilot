import asyncio
import logging
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.security import verify_password
from ..db.session import get_db
from ..models.admin import Admin
from ..models.email_task import EmailTask
from ..models.project import Project
from ..schemas.project import ProjectCreate
from ..services import project_service
from .auth import _allow_login, clear_attempts
from .confirm import confirm_action
from .deps import get_current_admin
from .ui import input_errors, redirect, render

router = APIRouter(prefix="/projects")
logger = logging.getLogger(__name__)


async def _list(request, db, admin, conflict=None):
    return render(
        request,
        "projects/list.html",
        admin,
        projects=await project_service.project_summaries(db),
        conflict=conflict,
        status_code=409 if conflict else 200,
    )


@router.get("", response_class=HTMLResponse)
async def project_list(
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: Admin = Depends(get_current_admin),
):
    return await _list(request, db, admin)


@router.get("/create", response_class=HTMLResponse)
async def project_create_form(request: Request, admin: Admin = Depends(get_current_admin)):
    return render(request, "projects/form.html", admin, values={}, errors={})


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
    return render(
        request, "projects/form.html", admin, values=project, project_id=project_id, errors={}
    )


async def _save(request, db, admin, project_id=None):
    form = await request.form()
    values = {"name": form.get("name", ""), "is_active": "is_active" in form}
    try:
        name = ProjectCreate(name=values["name"]).name
    except ValidationError as exc:
        return render(
            request,
            "projects/form.html",
            admin,
            values=values,
            project_id=project_id,
            errors=input_errors(exc),
            status_code=422,
        )
    if project_id:
        saved = await project_service.update_project(
            db, project_id, name=name, is_active=values["is_active"]
        )
        if not saved:
            return redirect(request, "projects", "项目已删除", False)
        return redirect(request, "projects", "项目已更新")
    project = await project_service.create_project(db, name=name)
    logger.warning("项目管理密钥已生成 admin=%s project=%s", admin.id, project.id)
    return redirect(request, "projects", "已创建项目。请配置默认通道，并为发信服务生成受限密钥。")


@router.post("/create")
async def project_create_submit(
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: Admin = Depends(get_current_admin),
):
    return await _save(request, db, admin)


@router.post("/{project_id}/edit")
async def project_edit_submit(
    project_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: Admin = Depends(get_current_admin),
):
    return await _save(request, db, admin, project_id)


async def _locked_project(request, db, project_id):
    project = await db.get(Project, project_id, with_for_update=True, populate_existing=True)
    if not project:
        raise HTTPException(404, "项目不存在")
    revision = (await request.form()).get("project_revision")
    if revision is not None and revision != (project.updated_at or project.created_at).isoformat():
        raise HTTPException(409, "项目或密钥已发生变化，请刷新列表后重新操作")
    return project


@router.post("/{project_id}/delete")
async def project_delete(
    project_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: Admin = Depends(get_current_admin),
):
    project = await _locked_project(request, db, project_id)
    queued, uncertain = (
        await db.execute(
            select(
                func.count().filter(EmailTask.status.in_(["pending", "retry"])),
                func.count().filter(EmailTask.status == "uncertain"),
            ).where(
                EmailTask.project_id == project_id,
                EmailTask.status.in_(["pending", "retry", "uncertain"]),
            )
        )
    ).one()
    confirmation = await confirm_action(
        request,
        admin,
        label="永久删除",
        back="/admin/projects",
        version=[project.updated_at, queued, uncertain],
        message=f"确定永久删除「{project.name}」？排队 {queued} 封，待核实 {uncertain} 封。"
        "全部密钥、通道、模板、历史任务与回调记录将一并删除，无法恢复。",
    )
    if confirmation:
        return confirmation
    deleted = await project_service.delete_project(db, project_id)
    if not deleted:
        await db.refresh(admin)
        return await _list(
            request, db, admin, "无法删除。请确认项目存在，并等待在途投递和未完成的回调结束。"
        )
    logger.warning("项目已删除 admin=%s project=%s", admin.id, project_id)
    return redirect(request, "projects", "项目已删除")


@router.post("/{project_id}/reveal-key")
async def reveal_api_key(
    project_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: Admin = Depends(get_current_admin),
):
    # 除已登录会话和 CSRF 外，每次仅为一个项目验证当前管理员密码。
    bucket = f"reveal:{admin.id}"
    if not _allow_login(bucket):
        return JSONResponse(
            {"error": "验证次数过多，请稍后重试"}, status_code=429, headers={"Retry-After": "60"}
        )
    password = (await request.form()).get("password", "")
    if not isinstance(password, str) or not await asyncio.to_thread(
        verify_password, password, admin.password_hash
    ):
        logger.warning("查看管理密钥验证失败 admin=%s project=%s", admin.id, project_id)
        return JSONResponse({"error": "管理员密码错误"}, status_code=422)
    clear_attempts(bucket)
    project = await project_service.get_project(db, project_id)
    if project is None:
        raise HTTPException(404, "项目不存在")
    key = project.api_key
    logger.warning("已查看管理密钥 admin=%s project=%s", admin.id, project_id)
    return JSONResponse({"key": key}, headers={"Cache-Control": "no-store"})


@router.post("/{project_id}/regenerate-key")
async def project_regenerate_key(
    project_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: Admin = Depends(get_current_admin),
):
    project = await _locked_project(request, db, project_id)
    confirmation = await confirm_action(
        request,
        admin,
        label="轮换",
        back="/admin/projects",
        version=project.api_key_hash,
        message=f"确定轮换「{project.name}」的管理密钥？旧管理密钥将立刻失效，调用方需更换。",
    )
    if confirmation:
        return confirmation
    if not await project_service.regenerate_api_key(db, project_id):
        return redirect(request, "projects", "项目已删除", False)
    logger.warning("已轮换管理密钥 admin=%s project=%s", admin.id, project_id)
    return redirect(request, "projects", "管理密钥已重新生成，旧值已失效。")


@router.post("/{project_id}/sender-key")
async def change_sender_key(
    project_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: Admin = Depends(get_current_admin),
):
    project = await _locked_project(request, db, project_id)
    form = await request.form()
    action = form.get("action")
    if action not in {"issue", "rotate", "revoke"}:
        raise HTTPException(400, "无效操作")
    if action == "issue":
        if (
            project.sender_key_hash
            or form.get("_confirmation")
            or request.headers.get("X-Mailpilot-Confirm")
        ):
            raise HTTPException(409, "发信密钥状态已变化，请刷新后选择重置或撤销")
    else:
        if not project.sender_key_hash:
            raise HTTPException(409, "发信密钥已撤销，请刷新项目列表")
        verb = "撤销" if action == "revoke" else "重置"
        confirmation = await confirm_action(
            request,
            admin,
            label=verb,
            back="/admin/projects",
            version=project.sender_key_hash,
            fields={"action": action},
            message=f"确定{verb}「{project.name}」的发信密钥？旧发信密钥将立即失效。",
        )
        if confirmation:
            return confirmation
    try:
        key = await project_service.change_sender_key(
            db,
            project,
            revoke=action == "revoke",
            replace=action == "rotate",
        )
    except project_service.SenderKeyConflict:
        raise HTTPException(409, "发信密钥已发生变化，请刷新后再操作") from None
    logger.warning("发信密钥变更 admin=%s project=%s action=%s", admin.id, project_id, action)
    if key is None:
        return redirect(request, "projects", "已撤销发信密钥")
    return render(request, "projects/sender_key.html", admin, project_name=project.name, key=key)
