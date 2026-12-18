import re
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from ..email_renderer.render import validate_variables
from ..models.project import Project
from ..models.smtp_config import SmtpConfig
from ..schemas.send import SendRequest, SendResponse, SendTemplateRequest
from ..services import idempotency, task_service, template_service
from .deps import get_current_project, get_db

router = APIRouter(tags=["send"])


async def _resolve_smtp_config(
    db: AsyncSession, project: Project, smtp_config_ref: str | None
) -> uuid.UUID | None:
    if smtp_config_ref is None:
        return None
    try:
        config_id = uuid.UUID(smtp_config_ref)
    except ValueError:
        raise HTTPException(status_code=400, detail="smtp_config 必须是有效的 UUID") from None
    config = await db.get(SmtpConfig, config_id)
    if not config or config.project_id != project.id or not config.is_active:
        raise HTTPException(status_code=400, detail=f"SMTP 配置 '{smtp_config_ref}' 不存在")
    return config.id


def _idempotency_key(request: Request) -> str | None:
    values = request.headers.getlist("Idempotency-Key")
    if not values:
        return None
    if len(values) != 1 or not re.fullmatch(r"[!-~]{1,128}", values[0]):
        raise HTTPException(
            422, "Idempotency-Key 必须为 1 至 128 个可见 ASCII 字符，且只允许一个值"
        )
    return values[0]


async def _enqueue(db, project, req, key):
    task_id = None
    if key is not None:
        try:
            task_id, current = await idempotency.reserve(db, project.id, key, req)
        except idempotency.KeyConflict:
            raise HTTPException(409, "此 Idempotency-Key 已用于不同的发送请求") from None
        if current is not None:
            return SendResponse(task_id=task_id, status=current)

    # 重放已成功的请求不重新读取通道或模板，配置变更不影响原结果。
    template_fields = {}
    if isinstance(req, SendTemplateRequest):
        tpl = await template_service.get_template_by_name(db, project.id, req.template)
        if not tpl:
            raise HTTPException(status_code=404, detail=f"模板 '{req.template}' 不存在")
        subject, body_html, body_text = template_service.render_preview(
            tpl.subject, tpl.body_html, tpl.body_text, req.variables
        )
        template_fields = {"template_id": req.template, "template_vars": req.variables}
    else:
        subject, body_html, body_text = req.subject, req.body_html, req.body_text
    smtp_config_id = await _resolve_smtp_config(db, project, req.smtp_config)
    task = await task_service.create_task(
        db,
        project.id,
        task_id=task_id,
        to_addrs=[str(e) for e in req.to],
        cc_addrs=[str(e) for e in req.cc] if req.cc else None,
        bcc_addrs=[str(e) for e in req.bcc] if req.bcc else None,
        reply_to=str(req.reply_to) if req.reply_to else None,
        subject=subject,
        body_html=body_html,
        body_text=body_text,
        priority=req.priority,
        max_retries=req.max_retries,
        smtp_config_id=smtp_config_id,
        webhook_url=str(req.webhook_url) if req.webhook_url else None,
        scheduled_at=req.scheduled_at,
        **template_fields,
    )
    return SendResponse(task_id=task.id, status=task.status)


@router.post("/send", response_model=SendResponse)
async def send_email(
    req: SendRequest,
    db: AsyncSession = Depends(get_db),
    project: Project = Depends(get_current_project),
    key: str | None = Depends(_idempotency_key),
):
    if not (req.body_html or "").strip() and not (req.body_text or "").strip():
        raise HTTPException(status_code=400, detail="body_html 和 body_text 至少提供一个")
    return await _enqueue(db, project, req, key)


@router.post("/send/template", response_model=SendResponse)
async def send_with_template(
    req: SendTemplateRequest,
    db: AsyncSession = Depends(get_db),
    project: Project = Depends(get_current_project),
    key: str | None = Depends(_idempotency_key),
):
    validate_variables(req.variables)
    return await _enqueue(db, project, req, key)
