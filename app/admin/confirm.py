"""敏感表单只在第二次提交时执行。无脚本时由同一个路由渲染确认页。"""

import hashlib
import hmac
import json

from fastapi import HTTPException
from fastapi.responses import JSONResponse
from itsdangerous import BadData, URLSafeTimedSerializer

from ..config import settings
from .ui import render

CONFIRM_SECONDS = 300


async def confirm_action(
    request, admin, *, label, message, version, back, fields=None, dismiss_label=None
):
    """在调用者持有行锁时核对动作、会话和资源版本。签名中不写入原始值。"""
    form = await request.form()
    fields = fields or {}
    intent = [request.state.csrf_token, request.url.path, fields, version]
    digest = hashlib.sha256(json.dumps(intent, sort_keys=True, default=str).encode()).hexdigest()
    signer = URLSafeTimedSerializer(settings.effective_session_secret, salt="admin-confirm-v1")
    preview = request.headers.get("X-Mailpilot-Confirm") == "1"
    token = None if preview else form.get("_confirmation")
    if token:
        try:
            previous = signer.loads(str(token), max_age=CONFIRM_SECONDS)
        except BadData:
            previous = ""
        if not hmac.compare_digest(previous, digest):
            raise HTTPException(409, "确认已过期或数据已变化，请刷新列表后重新操作")
        return None

    token = signer.dumps(digest)
    if preview:
        return JSONResponse(
            {
                "confirmation": token,
                "label": label,
                "message": message,
                "dismiss_label": dismiss_label or "取消",
            }
        )
    return render(
        request,
        "confirm.html",
        admin,
        label=label,
        message=message,
        token=token,
        back=back,
        dismiss_label=dismiss_label or "返回列表",
        fields=fields,
    )
