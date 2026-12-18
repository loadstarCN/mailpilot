"""管理端浏览器复核。仅测试 schema、回环地址和模拟任务，关闭 Worker。"""

import asyncio
import os
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import uvicorn
from playwright.async_api import async_playwright, expect
from sqlalchemy.engine import make_url

from app.main import app
from app.models import EmailTask, Project, WebhookEvent
from app.services import admin_service, project_service, stats_service, task_service
from tests.tls_helpers import make_certificate


@pytest.fixture
async def admin_site(database, project, configure, tmp_path):
    target = make_url(os.environ["MAILPILOT_TEST_DATABASE_URL"])
    assert target.host in {"127.0.0.1", "localhost", "::1"} and target.database.endswith("_test")
    user = "operator"
    password = secrets.token_hex(26)
    async with database() as db:
        await admin_service.ensure_default_admin(db, user, password)
        demo = await project_service.create_project(db, "dept-" + "R" * 80)
        queued = await task_service.create_task(
            db,
            demo.id,
            to_addrs=["qa-test@example.com"],
            subject="ORD-" + "M" * 180,
            body_text="test",
        )
    await configure(name="A")
    await configure(name="B", is_default=False)
    certificate, _ = make_certificate(tmp_path, "127.0.0.1")
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=0,
            ssl_certfile=str(certificate),
            lifespan="off",
            log_config=None,
            ws="none",
            access_log=True,
            timeout_graceful_shutdown=3,
        )
    )
    serve = asyncio.create_task(server.serve())
    try:
        async with asyncio.timeout(10):
            while not server.started:
                if serve.done():
                    await serve
                    raise RuntimeError("HTTP startup failed")
                await asyncio.sleep(0.05)
        root = "https://127.0.0.1:" + str(server.servers[0].sockets[0].getsockname()[1])
        async with async_playwright() as pw:
            engine = os.environ.get("MAILPILOT_TEST_BROWSER", "chromium")
            assert engine in {"chromium", "firefox", "webkit"}
            browser = await getattr(pw, engine).launch(headless=True)
            # 浏览器上下文使用临时自签名证书，请求拦截器仅放行该回环站点。
            ctx = await browser.new_context(
                ignore_https_errors=True, locale="zh-CN", viewport={"width": 1366, "height": 920}
            )
            ctx.set_default_timeout(5000)

            async def local_only(route):
                if route.request.url.startswith(root + "/"):
                    await route.continue_()
                else:
                    await route.abort()

            await ctx.route("**/*", local_only)
            p = await ctx.new_page()
            await p.goto(root + "/admin/login")
            await p.fill("#username", user)
            await p.fill("#password", password)
            await p.click("button.primary")
            await p.wait_for_url("**/dashboard")
            errors, external = [], []
            p.on("pageerror", lambda exc: errors.append(str(exc)[:100]))
            p.on(
                "request",
                lambda req: (
                    external.append(req.resource_type)
                    if not req.url.startswith(root + "/")
                    else None
                ),
            )
            try:
                yield p, root, demo, queued
                assert not external and not errors
            finally:
                await browser.close()
    finally:
        server.should_exit = True
        await asyncio.wait_for(serve, timeout=8)


async def test_viewport_matrix(admin_site, project):
    p, root, demo, queued = admin_site
    artifacts = os.environ.get("MAILPILOT_UI_ARTIFACTS")
    if artifacts:
        Path(artifacts).mkdir(parents=True, exist_ok=True)
    cases = 0
    for width in (320, 390, 820, 1024, 1440):
        await p.set_viewport_size({"width": width, "height": 860})
        for path in [
            "dashboard",
            "tasks",
            "monitoring",
            "projects",
            "smtp-configs",
            "templates",
            "api-docs",
            "account/change-password",
            "smtp-configs/create?project_id=" + str(project.id),
            "templates/create?project_id=" + str(project.id),
        ]:
            res = await p.goto(root + "/admin/" + path)
            assert res.status == 200 and "/admin/login" not in p.url
            await p.wait_for_function("typeof MP !== 'undefined'")
            if path.startswith(("templates/create", "smtp-configs/create")):
                await expect(p.locator("#project_id")).to_have_value(str(project.id))
            if path == "monitoring":
                await p.wait_for_selector("#trend .snapshot[data-last]")
            if path == "tasks":
                if width < 1024:
                    await p.click("#open-nav")
                    await expect(p.locator("#sidebar")).to_have_attribute("data-open", "")
                    await p.keyboard.press("Escape")
                    await expect(p.locator("#open-nav")).to_be_focused()
                await p.click(".detail-btn")
                await p.wait_for_selector("#task-data")
                await expect(p.locator("#task-title")).to_have_text(queued.subject)
                clipped = await p.locator("#task-modal").evaluate(
                    "el=>el.scrollWidth-el.clientWidth"
                )
                assert clipped <= 2, (width, clipped)
                await p.keyboard.press("Escape")
                await expect(p.locator(".detail-btn")).to_be_focused()
                await p.click("#theme-toggle")
            if path == "projects":
                body = await p.content()
                assert not any(secret in body for secret in [project.api_key, demo.api_key])
            stats = await p.evaluate("""() => {
              const w = window.innerWidth;
              let outside = [...document.querySelectorAll("main button, main a.btn, main input, main select")]
                .filter(t=>t.getClientRects().length && (t.getBoundingClientRect().left < -1 ||
                   t.getBoundingClientRect().right > w + 1)).map(t=>t.id||t.textContent.trim().slice(0,10));
              return [document.documentElement.scrollWidth-w, outside.slice(0,3)];
            }""")
            assert stats[0] <= 1 and not stats[1], (width, path, stats)
            cases += 1
            if artifacts and width in {390, 1440} and path in {"dashboard", "tasks", "monitoring"}:
                await p.screenshot(path=Path(artifacts) / f"{path}-{width}.png", full_page=True)
    assert cases == 50
    await p.route("**/monitoring/api/worker-status", lambda route: route.fulfill(status=503))
    await p.goto(root + "/admin/monitoring")
    await expect(p.locator("#ws-running")).to_have_text("状态未知")
    await p.wait_for_selector("#queue .snapshot[data-last]")
    await p.wait_for_selector("#trend .snapshot[data-last]")
    await p.unroute("**/monitoring/api/worker-status")
    await p.click("#refresh")
    await p.wait_for_selector("#worker .snapshot[data-last]")
    await expect(p.locator("#ws-running")).to_have_text("已停止")

    async def stalled(route):
        await route.fulfill(
            json={
                "running": True,
                "poll_healthy": False,
                "poll_age": 600,
                "active_tasks": 0,
                "concurrency": 5,
                "uptime_seconds": 3600,
                "callbacks": {"healthy": True, "errors": 0, "oldest_due": 0, "scan_age": 1},
            }
        )

    await p.route("**/monitoring/api/worker-status", stalled)
    await p.click("#refresh")
    await expect(p.locator("#ws-running")).to_have_text("轮询超时")
    await p.unroute("**/monitoring/api/worker-status")


async def test_competing_key_forms_and_confirmation(admin_site, database):
    p, root, demo, _ = admin_site
    base = root + "/admin/projects"
    endpoint = f"/admin/projects/{demo.id}/sender-key"
    stale = await p.context.new_page()
    await p.goto(base)
    await stale.goto(base)

    def action(page, value):
        return page.locator(f'form[action="{endpoint}"] button[value="{value}"]')

    await action(p, "issue").click()
    await expect(p.locator("#key-value")).to_be_visible()
    first = await p.locator("#key-value").text_content()
    async with stale.expect_response(root + endpoint) as conflict:
        await action(stale, "issue").click()
    assert (await conflict.value).status == 409
    await p.goto(base)
    await stale.goto(base)
    await action(p, "rotate").click()
    await expect(p.locator("#confirmation")).to_be_visible()
    await expect(p.locator("#confirmation [autofocus]")).to_be_focused()
    await p.keyboard.press("Escape")
    await expect(action(p, "rotate")).to_be_focused()
    await action(p, "rotate").click()
    await p.click("#confirmation [data-confirmed]")
    await expect(p.locator("#key-value")).to_be_visible()
    assert first != await p.locator("#key-value").text_content()
    async with stale.expect_response(root + endpoint) as conflict:
        await action(stale, "revoke").click()
    assert (await conflict.value).status == 409
    await expect(stale.locator(".toast")).to_contain_text("刷新")
    await stale.close()

    await p.goto(base)
    await action(p, "revoke").click()
    await p.click("#confirmation [data-confirmed]")
    await expect(action(p, "issue")).to_be_visible()
    delete = p.locator(f'form[action="/admin/projects/{demo.id}/delete"] button')
    await delete.click()
    await expect(p.locator("#confirm-message")).to_contain_text("排队 1 封")
    await p.click("#confirmation [autofocus]")
    async with database() as db:
        row = await db.get(Project, demo.id)
        assert row and not row.sender_key_hash
    await delete.click()
    await p.click("#confirmation [data-confirmed]")
    await expect(delete).to_have_count(0)
    async with database() as db:
        assert await db.get(Project, demo.id) is None


async def test_script_blocked_keeps_server_confirmation(admin_site, database):
    p, root, demo, _ = admin_site
    await p.route("**/static/js/**", lambda route: route.abort())
    await p.goto(root + "/admin/projects")
    assert await p.evaluate("typeof MP") == "undefined"
    await p.locator(f'form[action="/admin/projects/{demo.id}/delete"] button').click()
    await expect(p.locator('main input[name="_confirmation"]')).to_have_count(1)
    async with database() as db:
        assert await db.get(Project, demo.id) is not None
    await p.get_by_role("button", name="确认永久删除").click()
    await p.wait_for_url("**/admin/projects*")
    async with database() as db:
        assert await db.get(Project, demo.id) is None


async def test_search_and_cancel_do_not_expose_filters(admin_site):
    p, root, _, _ = admin_site
    urls = []
    p.on("request", lambda req: urls.append(req.url))
    await p.set_viewport_size({"width": 390, "height": 844})
    await p.goto(root + "/admin/tasks")
    await p.click(".search summary")
    await p.fill("#recipient", "qa-test@example.com")
    await p.fill("#subject", "ORD-MMMM")
    await p.click(".search button.primary")
    await p.wait_for_url("**/tasks?*q=*")
    await expect(p.locator(".detail-btn")).to_have_count(1)
    cancel = p.locator('form[action*="/cancel"] button')
    await cancel.click()
    modal = p.locator("#confirmation")
    keep = modal.get_by_role("button", name="保留任务", exact=True)
    await expect(keep).to_be_focused()
    await p.keyboard.press("Enter")
    await expect(modal).not_to_be_visible()
    await expect(cancel).to_be_visible()
    await cancel.click()
    await modal.get_by_role("button", name="取消投递", exact=True).click()
    await expect(p.locator('form[action*="/cancel"]')).to_have_count(0)
    await expect(p.locator("#recipient")).to_have_value("qa-test@example.com")
    await expect(p.locator("#subject")).to_have_value("ORD-MMMM")
    assert all("qa-test" not in url and "ORD-MMMM" not in url for url in urls)


@pytest.mark.parametrize("count", [1, 6])
async def test_dashboard_with_failures_and_history(admin_site, database, count):
    p, root, demo, queued = admin_site
    now = datetime.now(timezone.utc)
    async with database() as db:
        for i in range(count):
            db.add(
                EmailTask(
                    project_id=demo.id,
                    to_addrs=["qa-test@example.com"],
                    subject="订单发货通知 " + "A" * 120,
                    error="邮件服务器未响应 " + "B" * 100,
                    status="uncertain" if i == 0 else "failed",
                    result_at=now - timedelta(minutes=i),
                    body_text="test",
                )
            )
        db.add(
            EmailTask(
                project_id=demo.id,
                to_addrs=["qa-test@example.com"],
                subject="receipt",
                status="sent",
                sent_at=now,
                result_at=now,
                body_text="test",
            )
        )
        for n in range(1, 24):
            db.add(
                WebhookEvent(
                    task_id=queued.id,
                    delivery_round=n,
                    status="failed",
                    attempts=1,
                    finished_at=now,
                    last_error="HTTP 410",
                )
            )
        await db.commit()
    # 登录首页已读过一次快照，模拟等待缓存失效。
    async with database() as db:
        stats_service._snapshots.pop(db.get_bind(), None)
    for width in (320, 390, 820, 1024, 1181, 1440):
        await p.set_viewport_size({"width": width, "height": 900})
        await p.goto(root + "/admin/dashboard")
        await expect(p.locator(".exception-list a")).to_have_count(count)
        await expect(p.locator('[href*="callback_failed"]')).to_contain_text("23 次回调 · 1 个任务")
        assert await p.evaluate("""() => [...document.querySelectorAll(
            '.dashboard-grid, .queue-note, .exception, .ranking, .metric, .channels'
        )].every(e => e.scrollWidth <= e.clientWidth + 2) && document.documentElement.scrollWidth <= innerWidth+1"""), (
            width
        )
        artifacts = os.environ.get("MAILPILOT_UI_ARTIFACTS")
        if artifacts and width in {1440, 390} and count == 6:
            Path(artifacts).mkdir(parents=True, exist_ok=True)
            await p.screenshot(path=Path(artifacts) / f"exceptions-{width}.png", full_page=True)
    await p.click('[href*="callback_failed"]')
    await p.click(".detail-btn")
    await p.wait_for_selector("#task-data")
    await expect(p.locator("#callbacks ol li")).to_have_count(20)
    await p.click("#more-callbacks")
    await expect(p.locator("#callbacks ol li")).to_have_count(23)
    await expect(p.locator("#more-callbacks")).to_be_hidden()


async def test_theme_and_draft_preview_under_page_policy(admin_site):
    p, root, demo, _ = admin_site
    await p.click("#theme-toggle")
    await p.goto(f"{root}/admin/templates/create?project_id={demo.id}")
    await expect(p.locator("html")).to_have_attribute("data-theme", "light")
    await p.fill("#name", "order_update")
    await p.fill("#subject", "已发货 {{ number }}")
    await p.fill("#body_html", '<p style="color:rgb(12, 34, 56)">通知 {{ number }}</p>')
    example = '{"number":"MP-001"}'
    await p.fill("#example-vars", example)
    await p.click("#render-draft")
    await expect(p.locator("#draft-subject")).to_have_text("已发货 MP-001")
    paragraph = p.frame_locator("#preview").locator("p")
    await expect(paragraph).to_have_text("通知 MP-001")
    await expect(paragraph).to_have_css("color", "rgb(12, 34, 56)")
    assert await p.locator("#preview").get_attribute("sandbox") == ""
    await p.fill("#body_html", "{{ broken")
    await p.click("#template-editor button[type=submit]")
    await expect(p.locator("#body_html")).to_have_attribute("aria-invalid", "true")
    await expect(p.locator("#example-vars")).to_have_value(example)
