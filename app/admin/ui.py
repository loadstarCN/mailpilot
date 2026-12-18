"""管理端的页面上下文、表单反馈与安全的列表返回地址。"""

import hashlib
import uuid
from datetime import datetime
from pathlib import Path
from typing import Literal
from urllib.parse import urlencode

from fastapi import HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError

from ..core.outbound import InvalidDestination
from ..db import session
from .deps import get_flash, set_flash

ProjectFilter = uuid.UUID | Literal[""] | None
STATUS_LABELS = {
    "pending": "待发送",
    "processing": "发送中",
    "sent": "已发送",
    "failed": "失败",
    "retry": "等待重试",
    "partial": "部分拒收",
    "uncertain": "待核实",
    "cancelled": "已取消",
}
templates = Jinja2Templates(directory="templates")


# 代理和浏览器可能缓存数天。每次启动按实际文件内容生成地址，页面渲染时不再读盘。
def _static_urls() -> dict[str, str]:
    root = Path(__file__).resolve().parents[2] / "static"
    urls = {}
    for path in root.rglob("*"):
        if path.is_file() and path.suffix in {".css", ".js", ".svg"}:
            name = path.relative_to(root).as_posix()
            version = hashlib.sha256(path.read_bytes()).hexdigest()[:16]
            urls[name] = f"/static/{name}?v={version}"
    return urls


_STATIC_URLS = _static_urls()


def static_url(name: str) -> str:
    return _STATIC_URLS[name]


def local_time(value: datetime | str | None, fmt="%Y-%m-%d %H:%M") -> str:
    if not value:
        return "—"
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return value.astimezone(session.display_zone).strftime(fmt)


def query_string(values: dict, **changes) -> str:
    params = {k: v for k, v in (values | changes).items() if v is not None and v != ""}
    return "?" + urlencode(params) if params else ""


def page_numbers(page: int, total: int):
    return sorted({1, total, *range(max(1, page - 2), min(total, page + 2) + 1)})


templates.env.filters["localtime"] = local_time
templates.env.globals.update(
    status_labels=STATUS_LABELS,
    static_url=static_url,
    zone_name=lambda: session.display_zone.key,
    query_string=query_string,
    page_numbers=page_numbers,
)


def render(request, name, admin, *, status_code=200, **context):
    flash = get_flash(request)
    response = templates.TemplateResponse(
        request,
        name,
        {"admin": admin, "flash": flash, **context},
        status_code=status_code,
    )
    if flash:
        response.delete_cookie("mp_flash")
    return response


def redirect(
    request: Request, path: str, message: str, success=True, *, keep=("project_id", "page")
):
    # 仅保留当前列表的筛选参数，绝不接受客户端提供的完整返回地址。
    target = "/admin/" + path + query_string({k: request.query_params.get(k) for k in keep})
    response = RedirectResponse(url=target, status_code=303)
    set_flash(response, message, "success" if success else "error")
    return response


def selected_project(projects, project_id):
    if project_id and not any(p.id == project_id for p in projects):
        raise HTTPException(404, "项目不存在或已删除，请返回列表重新选择")
    if not project_id and len(projects) == 1:
        return str(projects[0].id)
    return str(project_id or "")


def submitted_project(form):
    try:
        return uuid.UUID(str(form.get("project_id", "")))
    except ValueError:
        return None


def input_errors(exc: ValidationError) -> dict[str, str]:
    messages = {}
    for error in exc.errors(include_input=False, include_context=True):
        name = str(error["loc"][0]) if error["loc"] else "form"
        info = error.get("ctx", {})
        message = {
            "string_too_short": "请填写此项",
            "string_too_long": f"最多输入 {info.get('max_length')} 个字符",
            "int_parsing": "请输入整数",
            "greater_than_equal": f"不能小于 {info.get('ge')}",
            "less_than_equal": f"不能大于 {info.get('le')}",
            "string_pattern_mismatch": "包含不允许的字符，请检查输入",
            "missing": "请填写此项",
        }.get(error["type"], error["msg"].removeprefix("Value error, "))
        if name in {"from_email", "reply_to"}:
            message = "请输入有效的邮箱地址"
        messages.setdefault(name, message)
    return messages


async def form_errors(db, admin, exc):
    if isinstance(exc, ValidationError):
        return 422, input_errors(exc)
    if isinstance(exc, InvalidDestination):
        field = "password" if "密码" in str(exc) else "is_default" if "默认" in str(exc) else "host"
        return 422, {field: str(exc)}
    if isinstance(exc, IntegrityError):
        code = getattr(exc.orig, "sqlstate", None)
        if code not in {"23505", "23503"}:
            raise exc
        await db.rollback()
        await db.refresh(admin)
        if code == "23503":
            return 409, {"project_id": "关联项目已删除，请重新选择"}
        return 409, {"name": "名称或默认配置冲突，请检查后再保存"}
    raise exc
