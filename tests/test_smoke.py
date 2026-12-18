"""发布探针只进行无凭据的本地读取，拒绝不完整或过期的静态文件。"""

import hashlib

import httpx
import pytest

from app.admin.ui import static_url
from scripts.smoke import ROOT, probe


def test_static_urls_use_file_contents():
    root = ROOT / "static"
    for path in root.rglob("*"):
        if path.is_file() and path.suffix in {".css", ".js", ".svg"}:
            name = path.relative_to(root).as_posix()
            version = hashlib.sha256(path.read_bytes()).hexdigest()[:16]
            assert static_url(name) == f"/static/{name}?v={version}"
    with pytest.raises(KeyError):
        static_url("../.env")


@pytest.mark.parametrize(
    "case",
    [
        "normal",
        "not_ready",
        "login",
        "policy",
        "auth",
        "unversioned",
        "wrong_hash",
        "missing",
        "old",
        "mime",
    ],
)
def test_smoke_gate(case):
    def asset(name):
        if case == "unversioned":
            return "/static/" + name
        if case == "wrong_hash":
            return f"/static/{name}?v=0000000000000000"
        return static_url(name)

    def handle(request):
        assert request.method == "GET"
        path = request.url.path
        if path == "/api/v1/ready":
            return httpx.Response(200, json=[] if case == "not_ready" else {"status": "ok"})
        if path == "/api/v1/tasks":
            return httpx.Response(200 if case == "auth" else 401)
        if path == "/admin/login":
            return httpx.Response(
                200,
                headers={
                    "cache-control": "no-store",
                    "content-security-policy": "" if case == "policy" else "script-src 'self'",
                },
                text=""
                if case == "login"
                else (
                    '<form action="/admin/login"><input name="password"></form>'
                    f'<link href="{asset("css/app.css")}"><script src="{asset("js/app.js")}"></script>'
                ),
            )
        assert path in {"/static/css/app.css", "/static/js/app.js"}
        if case == "missing" and path.endswith(".css"):
            return httpx.Response(404)
        mime = "text/css" if path.endswith(".css") else "application/javascript"
        if case == "mime":
            mime = "text/html"
        content = (ROOT / path.lstrip("/")).read_bytes()
        assert request.url.query == f"v={hashlib.sha256(content).hexdigest()[:16]}".encode()
        if case == "old" and path.endswith(".js"):
            content = b"old"
        return httpx.Response(
            200, headers={"content-type": mime + "; charset=utf-8"}, content=content
        )

    with httpx.Client(
        transport=httpx.MockTransport(handle), base_url="http://127.0.0.1:8000"
    ) as client:
        assert probe(client) == (case == "normal")
