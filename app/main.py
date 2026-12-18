import asyncio
import secrets
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError
from sqlalchemy.exc import DataError, IntegrityError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.base import BaseHTTPMiddleware

from .admin import admin_router
from .admin.deps import _RedirectToLogin
from .admin.ui import templates
from .api import api_router
from .config import settings
from .core.outbound import InvalidDestination
from .db.session import close_db, init_db
from .email_renderer.render import InvalidTemplate
from .services.admin_service import ensure_default_admin
from .worker.loop import worker_loop
from .worker.state import worker_state


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        admin_page = request.url.path.startswith("/admin")
        if admin_page:
            request.state.csp_nonce = secrets.token_urlsafe(18)
        response = await call_next(request)
        if admin_page or request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        if admin_page:
            # 首屏主题脚本只接受本次响应的随机数。隔离的 srcdoc 邮件预览需要行内样式。
            response.headers["Content-Security-Policy"] = (
                "default-src 'none'; base-uri 'none'; object-src 'none'; "
                f"script-src 'self' 'nonce-{request.state.csp_nonce}'; "
                "style-src 'self' 'unsafe-inline'; img-src 'self' data:; font-src 'self'; "
                "connect-src 'self'; frame-src 'self'; frame-ancestors 'self'; form-action 'self'"
            )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "SAMEORIGIN"
        response.headers["Referrer-Policy"] = (
            "no-referrer" if admin_page else "strict-origin-when-cross-origin"
        )
        return response


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings.validate_startup()
    await init_db(settings.database_url)
    try:
        from .db.session import async_session_maker

        async with async_session_maker() as db:
            await ensure_default_admin(
                db, settings.admin_default_username, settings.admin_default_password
            )
        worker_task = asyncio.create_task(worker_loop())
        try:
            yield
        finally:
            worker_state.running = False
            worker_task.cancel()
            try:
                await worker_task
            except asyncio.CancelledError:
                pass
    finally:
        await close_db()


app = FastAPI(
    title="Mailpilot",
    version="0.1.0",
    lifespan=lifespan,
    # 生产环境禁用交互式文档，避免暴露 API 结构
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)
app.add_middleware(SecurityHeadersMiddleware)
app.include_router(api_router)
app.include_router(admin_router)
app.mount("/static", StaticFiles(directory="static"), name="static")


@app.exception_handler(_RedirectToLogin)
async def redirect_to_login_handler(request: Request, exc: _RedirectToLogin):
    return RedirectResponse(url="/admin/login", status_code=303)


@app.get("/")
async def root():
    return RedirectResponse(url="/admin/dashboard", status_code=303)


def _html_admin(request: Request) -> bool:
    return request.url.path.startswith("/admin/") and "text/html" in request.headers.get(
        "accept", ""
    )


@app.exception_handler(StarletteHTTPException)
async def http_error(request: Request, exc: StarletteHTTPException):
    if _html_admin(request) and exc.status_code in (400, 403, 404, 409, 422):
        return _input_error(request, str(exc.detail), exc.status_code)
    return await http_exception_handler(request, exc)


def _input_error(request: Request, message: str, status_code: int):
    if _html_admin(request):
        section = request.url.path.split("/")[2]
        if section not in {"projects", "tasks", "templates", "smtp-configs", "monitoring"}:
            section = "dashboard"
        if status_code == 403:
            message = "本页的验证信息已失效，请重新打开页面后再试。"
        elif message == "Not Found":
            message = "页面不存在或已被移除。"
        return templates.TemplateResponse(
            request,
            "error.html",
            {"status": status_code, "message": message, "back": "/admin/" + section},
            status_code=status_code,
        )
    if request.url.path.startswith("/admin/"):
        return PlainTextResponse(message, status_code=status_code)
    return JSONResponse({"detail": message}, status_code=status_code)


@app.exception_handler(InvalidDestination)
@app.exception_handler(InvalidTemplate)
async def invalid_input(request: Request, exc: ValueError):
    return _input_error(request, str(exc), 422)


@app.exception_handler(RequestValidationError)
@app.exception_handler(ValidationError)
async def validation_error(request: Request, exc):
    # 过滤 Pydantic 的 input 和 ctx，避免把密码、正文或其他敏感内容回显给客户端。
    errors = [{key: item[key] for key in ("loc", "msg", "type")} for item in exc.errors()]
    if _html_admin(request) and isinstance(exc, RequestValidationError):
        return _input_error(request, "链接中的编号、筛选条件或页码无效，请返回后重新选择。", 422)
    if request.url.path.startswith("/admin/"):
        return _input_error(
            request,
            "输入无效，" + "，".join(".".join(map(str, e["loc"])) + " " + e["msg"] for e in errors),
            422,
        )
    return JSONResponse({"detail": errors}, status_code=422)


@app.exception_handler(IntegrityError)
async def constraint_error(request: Request, exc: IntegrityError):
    code = getattr(exc.orig, "sqlstate", None)
    if code == "23505":
        return _input_error(request, "名称或默认配置冲突，请检查后重试", 409)
    if code == "23503":
        return _input_error(request, "关联记录不存在或已发生变化", 409)
    raise exc


@app.exception_handler(DataError)
async def data_error(request: Request, exc: DataError):
    return _input_error(request, "输入数据格式或长度无效", 422)
