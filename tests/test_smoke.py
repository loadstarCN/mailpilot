"""发布探针只进行无凭据的本地读取，拒绝不完整或过期的静态文件。"""

import httpx
import pytest

from scripts.smoke import ROOT, probe


@pytest.mark.parametrize(
    "case", ["normal", "not_ready", "login", "policy", "auth", "missing", "old", "mime"]
)
def test_smoke_gate(case):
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
                    '<link href="/static/css/app.css"><script src="/static/js/app.js"></script>'
                ),
            )
        assert path in {"/static/css/app.css", "/static/js/app.js"}
        if case == "missing" and path.endswith(".css"):
            return httpx.Response(404)
        mime = "text/css" if path.endswith(".css") else "application/javascript"
        if case == "mime":
            mime = "text/html"
        content = (ROOT / path.lstrip("/")).read_bytes()
        if case == "old" and path.endswith(".js"):
            content = b"old"
        return httpx.Response(
            200, headers={"content-type": mime + "; charset=utf-8"}, content=content
        )

    with httpx.Client(
        transport=httpx.MockTransport(handle), base_url="http://127.0.0.1:8000"
    ) as client:
        assert probe(client) == (case == "normal")
