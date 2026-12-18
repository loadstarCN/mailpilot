from functools import lru_cache
from pathlib import Path

from fastapi import APIRouter, Depends, Request
from fastapi.responses import FileResponse, HTMLResponse
from markdown_it import MarkdownIt
from markupsafe import Markup

from ..models.admin import Admin
from .deps import get_current_admin
from .ui import render

router = APIRouter()
API_MD_PATH = Path(__file__).resolve().parents[2] / "docs" / "api.md"


@lru_cache(maxsize=1)
def _api_guide(modified: int):
    """只渲染随应用发布的 Markdown，禁用原始 HTML，在线页与下载文件共用正文。"""
    markdown = MarkdownIt("commonmark", {"html": False}).enable("table")
    tokens = markdown.parse(API_MD_PATH.read_text(encoding="utf-8"))
    if tokens and tokens[0].tag == "h1":
        tokens = tokens[3:]
    navigation = []
    for i, token in enumerate(tokens):
        if token.type == "heading_open" and token.tag == "h2":
            anchor = f"section-{len(navigation) + 1}"
            token.attrSet("id", anchor)
            navigation.append((anchor, tokens[i + 1].content))
    html = markdown.renderer.render(tokens, markdown.options, {})
    return navigation, Markup(html)


@router.get("/api-docs", response_class=HTMLResponse)
async def api_docs(
    request: Request,
    admin: Admin = Depends(get_current_admin),
):
    toc, content = _api_guide(API_MD_PATH.stat().st_mtime_ns)
    return render(request, "api_docs/index.html", admin, toc=toc, guide=content)


@router.get("/api-docs/download")
async def api_docs_download(
    admin: Admin = Depends(get_current_admin),
):
    return FileResponse(
        path=str(API_MD_PATH),
        filename="mailpilot-api.md",
        media_type="text/markdown",
    )
