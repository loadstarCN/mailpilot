import uuid
from datetime import date, datetime, time, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from ..db import session
from ..db.session import get_db
from ..email_renderer.render import InvalidTemplate
from ..models.admin import Admin
from ..models.email_task import EmailTask
from ..services import project_service, task_service, template_service
from . import search
from .confirm import confirm_action
from .deps import get_current_admin
from .ui import (
    STATUS_LABELS,
    ProjectFilter,
    local_time,
    query_string,
    redirect,
    render,
    selected_project,
)

router = APIRouter(prefix="/tasks")
FILTERS = ("project_id", "status", "task_id", "start", "end", "q", "page")


def _midnight(day: date):
    return datetime.combine(day, time.min, tzinfo=session.display_zone)


def _search_url(request, data):
    # 日志可见的字段仅保留非敏感筛选项。分页、操作和返回地址只传随机编号。
    params = {k: data.get(k) for k in FILTERS if k not in ("q", "page")}
    recipient = str(data.get("recipient", "")).strip()
    subject = str(data.get("subject", "")).strip()
    if recipient or subject:
        params["q"] = search.remember(request, recipient, subject)
    return RedirectResponse("/admin/tasks" + query_string(params), status_code=303)


@router.post("/search")
async def task_search(request: Request, admin: Admin = Depends(get_current_admin)):
    return _search_url(request, await request.form())


@router.get("", response_class=HTMLResponse)
async def task_list(
    request: Request,
    status: str = "",
    project_id: ProjectFilter = None,
    task_id: str = Query("", max_length=64),
    q: str = Query("", max_length=48),
    start: str = Query("", max_length=10),
    end: str = Query("", max_length=10),
    page: int = Query(1, ge=1, le=1_000_000_000),
    db: AsyncSession = Depends(get_db),
    admin: Admin = Depends(get_current_admin),
):
    if "recipient" in request.query_params or "subject" in request.query_params:
        return _search_url(request, request.query_params)
    recipient, subject = search.lookup(request, q) if q else ("", "")
    projects = await project_service.list_projects(db)
    if project_id:
        selected_project(projects, project_id)
    filters = {k: request.query_params.get(k, "") for k in FILTERS}
    errors = {}
    if (
        status
        and status not in STATUS_LABELS
        and status not in ("exceptions", "callback_pending", "callback_failed")
    ):
        errors["status"] = "请选择有效状态"
    try:
        target = uuid.UUID(task_id.strip()) if task_id.strip() else None
    except ValueError:
        errors["task_id"] = "请输入完整的任务 UUID"
    since = before = None
    for key, value in (("start", start), ("end", end)):
        if not value:
            continue
        try:
            day = date.fromisoformat(value)
            if key == "start":
                since = _midnight(day)
            else:
                before = _midnight(day + timedelta(days=1))
        except (ValueError, OverflowError):
            errors[key] = "请输入有效日期"
    if since and before and since >= before:
        errors["end"] = "结束日期不能早于开始日期"

    items, total = [], 0
    if not errors:
        items, total = await task_service.list_tasks(
            db,
            project_id=project_id or None,
            status=status,
            page=page,
            page_size=20,
            task_id=target,
            recipient=recipient.strip(),
            subject=subject.strip(),
            since=since,
            before=before,
        )
    return render(
        request,
        "tasks/list.html",
        admin,
        status_code=422 if errors else 200,
        tasks=items,
        projects=projects,
        filters=filters,
        recipient=recipient,
        subject=subject,
        errors=errors,
        project_map={str(p.id): p.name for p in projects},
        total=total,
        page=page,
        total_pages=(total + 19) // 20,
        selected_project_id=str(project_id or ""),
        show_details=bool(task_id.strip() and items),
    )


async def _confirm_task(
    request, db, admin, task_id, action: Literal["retry", "retry-rejected", "cancel"]
):
    task = await db.get(
        EmailTask,
        task_id,
        with_for_update=True,
        options=(
            load_only(
                EmailTask.id,
                EmailTask.subject,
                EmailTask.status,
                EmailTask.delivery_round,
                EmailTask.rejected_recipients,
                EmailTask.requested_smtp_id,
                EmailTask.smtp_config_id,
                EmailTask.retry_task_id,
            ),
        ),
    )
    if not task:
        raise HTTPException(404, "任务不存在")
    form = await request.form()
    if form.get("expected_round", "1") != str(task.delivery_round):
        raise HTTPException(409, "任务已进入新一轮，请刷新后重新核对")
    temporary = len(task.temporary_refusals)
    if action == "retry":
        if task.status != "failed" or task.retry_task_id:
            raise HTTPException(409, "当前任务不能整封重试，请刷新后核对投递结果")
        label = "整封重试"
        permanent = len(task.rejected_recipients or {}) - temporary
        route = "沿用指定通道。" if task.requested_smtp_id else "重新选择当前默认通道。"
        detail = f"将重试全部地址，含 {permanent} 个永久拒收地址。{route}请确认失败原因已解决。"
    elif action == "retry-rejected":
        if (
            task.status not in {"partial", "failed"}
            or task.retry_task_id
            or not temporary
            or not task.smtp_config_id
        ):
            raise HTTPException(409, "当前无法补发，请刷新后核对临时拒收记录与原通道")
        label = "补发"
        detail = f"仅补发 {temporary} 个临时拒收地址。已接收和永久拒收地址不会收到补发。"
    else:
        if task.status not in {"pending", "retry"}:
            raise HTTPException(409, "任务已离开等待队列，无法取消")
        label = "取消投递"
        detail = "取消后，系统将停止发送这封邮件。"
    return await confirm_action(
        request,
        admin,
        label=label,
        dismiss_label="保留任务" if action == "cancel" else None,
        back="/admin/tasks" + query_string({key: request.query_params.get(key) for key in FILTERS}),
        message=f"「{task.subject}」第 {task.delivery_round} 轮，确定{label}？{detail}",
        version=[
            task.status,
            task.delivery_round,
            task.retry_task_id,
            task.smtp_config_id,
            task.rejected_recipients,
        ],
        fields={"expected_round": str(task.delivery_round)},
    )


@router.post("/{task_id}/retry")
async def task_retry(
    task_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: Admin = Depends(get_current_admin),
):
    if confirmation := await _confirm_task(request, db, admin, task_id, "retry"):
        return confirmation
    expected = int((await request.form()).get("expected_round", "1"))
    success, msg = await task_service.retry_task(db, task_id, expected_round=expected)
    return redirect(request, "tasks", msg, success, keep=FILTERS)


CallbackFilter = Literal["", "callback_pending", "callback_failed"]


async def _callback_page(db, task_id, state, before_round=None):
    events = await task_service.webhook_history(db, task_id, state=state, before_round=before_round)
    return {
        "callbacks": [
            {
                "event_id": str(item.id),
                "round": item.delivery_round,
                "state": ("推送中" if item.lease_id else "待重试" if item.attempts else "待推送")
                if not item.finished_at
                else "已终止"
                if item.last_error
                else "已送达",
                "status": STATUS_LABELS.get(item.status, item.status),
                "attempts": item.attempts,
                "last_error": item.last_error,
                "created_at": local_time(item.created_at, "%Y-%m-%d %H:%M:%S"),
                "next_at": local_time(item.next_attempt_at, "%Y-%m-%d %H:%M:%S")
                if item.next_attempt_at and not item.lease_id
                else None,
            }
            for item in events[:20]
        ],
        "before_round": events[19].delivery_round if len(events) > 20 else None,
    }


@router.get("/{task_id}/callbacks")
async def task_callbacks(
    task_id: uuid.UUID,
    before_round: int = Query(ge=1, le=2_147_483_647),
    state: CallbackFilter = "",
    db: AsyncSession = Depends(get_db),
    admin: Admin = Depends(get_current_admin),
):
    return await _callback_page(db, task_id, state, before_round)


@router.get("/{task_id}/preview")
async def task_preview(
    task_id: uuid.UUID,
    request: Request,
    state: CallbackFilter = "",
    db: AsyncSession = Depends(get_db),
    admin: Admin = Depends(get_current_admin),
):
    task = await task_service.get_task(db, task_id)
    if not task:
        return JSONResponse({"error": "任务不存在"}, status_code=404)

    history = await _callback_page(db, task.id, state)
    result: dict = {
        "delivery_round": task.delivery_round,
        **history,
        "id": str(task.id),
        "subject": task.subject,
        "project_id": str(task.project_id),
        "status_label": STATUS_LABELS.get(task.status, task.status),
        "smtp_config_id": str(
            task.bound_smtp_id or task.smtp_config_id or task.requested_smtp_id or ""
        ),
        "smtp_name": task.smtp_name,
        "smtp_from": task.smtp_from,
        "message_id": task.smtp_message_id,
        "retry_count": task.retry_count,
        "max_retries": task.max_retries,
        "attempts": [
            {
                **entry,
                "at": local_time(entry["at"], "%Y-%m-%d %H:%M:%S"),
                "data_at": local_time(entry.get("data_at"), "%Y-%m-%d %H:%M:%S")
                if entry.get("data_at")
                else None,
            }
            for entry in task.attempt_history or []
        ],
        "times": {
            label: local_time(value, "%Y-%m-%d %H:%M:%S")
            for label, value in (
                ("任务创建", task.created_at),
                ("本轮入队", task.queued_at),
                ("计划发送", task.scheduled_at),
                ("最近领取", task.processing_at),
                ("预留额度", task.reserved_at),
                ("提交正文", task.delivery_started_at),
                ("接受邮件", task.sent_at),
                ("结果记录", task.result_at),
                ("下次重试", task.next_retry_at),
            )
            if value
        },
        "rejected_recipients": task.rejected_recipients,
        "retry_task_id": str(task.retry_task_id) if task.retry_task_id else None,
        "status": task.status,
        "error": task.error,
        "to_addrs": list(task.to_addrs or []),
        "cc_addrs": list(task.cc_addrs) if task.cc_addrs else None,
        "created_at": task.created_at.isoformat() if task.created_at else None,
    }

    if not task.template_id or task.body_html is not None or task.body_text is not None:
        result["type"] = "snapshot" if task.template_id else "direct"
        if task.template_id:
            result["template_vars"] = task.template_vars
        result["body_html"] = task.body_html
        result["body_text"] = task.body_text
    else:
        result["template_vars"] = task.template_vars
        tpl = await template_service.get_template_by_name(db, task.project_id, task.template_id)
        if not tpl or tpl.created_at > task.created_at:
            # 未保存快照的旧任务不允许关联同名新建的模板。
            result["type"] = "deleted"
            result["warning"] = "原始模板已删除，无法渲染预览"
            result["body_html"] = None
            result["body_text"] = None
        else:
            # 检查模板是否在任务创建后被修改
            modified = tpl.updated_at and task.created_at and tpl.updated_at > task.created_at
            try:
                subject, body_html, body_text = template_service.render_preview(
                    tpl.subject,
                    tpl.body_html,
                    tpl.body_text,
                    task.template_vars or {},
                )
                result["subject"] = subject
                result["body_html"] = body_html
                result["body_text"] = body_text
            except InvalidTemplate:
                result["body_html"] = None
                result["body_text"] = None
                result["type"] = "invalid"
                result["warning"] = "旧任务没有内容快照，当前模板或变量无法渲染"
                return JSONResponse(result)

            if modified:
                result["type"] = "modified"
                result["warning"] = "模板在此邮件发送后已被修改，以下内容可能与实际发送不一致"
            else:
                result["type"] = "ok"

    return JSONResponse(result)


@router.post("/{task_id}/cancel")
async def task_cancel(
    task_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: Admin = Depends(get_current_admin),
):
    if confirmation := await _confirm_task(request, db, admin, task_id, "cancel"):
        return confirmation
    success, msg = await task_service.cancel_task(db, task_id)
    return redirect(request, "tasks", msg, success, keep=FILTERS)


@router.post("/{task_id}/retry-rejected")
async def task_retry_rejected(
    task_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: Admin = Depends(get_current_admin),
):
    if confirmation := await _confirm_task(request, db, admin, task_id, "retry-rejected"):
        return confirmation
    new_id = await task_service.retry_rejected(db, task_id)
    if new_id:
        return redirect(request, "tasks", f"临时拒收地址的补发任务 {new_id}", keep=FILTERS)
    return redirect(request, "tasks", "没有可补发的临时拒收地址或原通道已删除", False, keep=FILTERS)
