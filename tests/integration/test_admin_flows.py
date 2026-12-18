import asyncio
import re
import time
import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from app.admin.csrf import generate_csrf_token
from app.db import session
from app.main import app
from app.models import EmailTask, Project, SmtpConfig, WebhookEvent
from app.services import (
    admin_service,
    project_service,
    stats_service,
    task_service,
    template_service,
)
from app.worker import loop as worker
from app.worker.state import CallbackHealth, worker_state
from tests.integration.conftest import confirmed


@pytest.fixture
async def admin(database, client):
    async with database() as db:
        await admin_service.ensure_default_admin(db, "operator", "test-only-admin-password")
    login = await client.post(
        "/admin/login",
        data={
            "username": "operator",
            "password": "test-only-admin-password",
        },
    )
    assert login.status_code == 303
    cookie = login.cookies["mp_session"]
    assert "Secure" in login.headers["set-cookie"] and "HttpOnly" in login.headers["set-cookie"]
    return client, {"_csrf_token": generate_csrf_token(cookie)}


async def test_admin_template_create_edit_preview_and_delete(admin, project, enqueue):
    client, csrf = admin
    form = {
        **csrf,
        "project_id": str(project.id),
        "name": "invoice",
        "subject": "Hello {{ title }}",
        "body_html": "<h1>{{ title }}</h1>",
        "body_text": "Hello {{ title }}",
        "description": "demo",
    }
    url = "/admin/templates"
    assert (await client.get(url + "/create")).status_code == 200
    for change in ({"name": "a/b"}, {"body_html": "{{ invalid"}, {"subject": ""}):
        response = await client.post(url + "/create", data=form | change)
        assert response.status_code == 422
    assert (await client.post(url + "/create", data=form)).status_code == 303
    duplicate = await client.post(url + "/create", data=form)
    assert duplicate.status_code == 409
    tpl = (await client.get("/api/v1/templates/invoice")).json()
    page = await client.get(url)
    assert 'sandbox=""' in page.text and "default-src 'none'" in page.text
    item = url + "/" + tpl["id"]
    raw = await client.get(item + "/preview")
    assert raw.headers["content-type"].startswith("text/plain")
    assert raw.headers["x-content-type-options"] == "nosniff"
    assert raw.text == form["body_html"]
    rendered = await client.post(item + "/preview", data=csrf | {"variables": '{"title":"A&B"}'})
    assert rendered.headers["content-type"].startswith("text/plain")
    assert rendered.text == "<h1>A&amp;B</h1>"
    invalid = await client.post(item + "/preview", data=csrf | {"variables": "[]"})
    assert invalid.status_code == 400
    assert (await client.get(item + "/edit")).status_code == 200
    edit = form | {"body_text": "", "description": "", "is_active": "on"}
    assert (await client.post(item + "/edit", data=edit)).status_code == 303
    tpl = (await client.get("/api/v1/templates/invoice")).json()
    assert tpl["body_text"] is None and tpl["description"] is None
    job = await enqueue(
        template_id="invoice",
        template_vars={"title": "preserved"},
        body_html="<p>snapshot</p>",
        body_text=None,
    )
    assert (await confirmed(client, item + "/delete", csrf)).status_code == 303
    preview = (await client.get(f"/admin/tasks/{job.id}/preview")).json()
    assert preview["type"] == "snapshot" and preview["body_html"] == "<p>snapshot</p>"
    assert 'sandbox=""' in (await client.get("/admin/tasks")).text
    assert (await confirmed(client, f"/admin/tasks/{job.id}/cancel", csrf)).status_code == 303
    assert (await client.get(f"/api/v1/tasks/{job.id}")).json()["status"] == "cancelled"


async def test_admin_smtp_validation_and_secret_binding(admin, project, database):
    client, csrf = admin
    path = "/admin/smtp-configs"
    form = {
        **csrf,
        "project_id": str(project.id),
        "host": "smtp.invalid",
        "port": "465",
        "use_ssl": "on",
        "username": "name",
        "password": "never-return-this",
        "from_email": "name@example.com",
        "from_name": "Display",
        "is_default": "on",
    }
    for change in (
        {"max_per_day": "-1"},
        {"port": "hello"},
        {"host": "127.0.0.1"},
        {"password": ""},
        {"from_email": "bad address"},
    ):
        resp = await client.post(path + "/create", data=form | change)
        assert resp.status_code == 422 and form["password"] not in resp.text
    resp = await client.post(path + "/create", data=form)
    assert resp.status_code == 303
    config = (await client.get("/api/v1/config/smtp")).json()[0]
    edit = f"{path}/{config['id']}/edit"
    page = await client.get(edit)
    assert page.status_code == 200 and form["password"] not in page.text
    revision = re.search(r'name="revision" value="(\d+)"', page.text)[1]
    edit_form = form | {"password": "", "from_name": "", "is_active": "on", "revision": revision}
    assert (await client.post(edit, data=edit_form | {"host": "smtp2.invalid"})).status_code == 422
    assert (await client.post(edit, data=edit_form)).status_code == 303
    async with database() as db:
        saved = await db.get(SmtpConfig, uuid.UUID(config["id"]))
        assert saved.host == form["host"] and saved.use_ssl and not saved.use_tls
        assert saved.from_name is None
    response = await client.post(
        "/api/v1/send",
        json={
            "to": ["test@example.com"],
            "subject": "demo",
            "body_text": "text",
            "smtp_config": config["id"],
        },
    )
    assert response.status_code == 200
    assert (await confirmed(client, f"{path}/{config['id']}/delete", csrf)).status_code == 303
    assert (await client.get("/api/v1/config/smtp")).json() == []


async def test_admin_project_rotation_and_protected_monitoring(admin, database):
    client, csrf = admin
    for path in (
        "projects/create",
        "smtp-configs/create",
        "monitoring/api/worker-status",
        "monitoring/api/queue-depth",
        "api-docs/download",
    ):
        assert (await client.get("/admin/" + path)).status_code == 200
    for period, expected in (("day", 24), ("week", 7), ("month", 30)):
        response = await client.get(f"/admin/monitoring/api/trend?period={period}")
        assert len(response.json()) == expected
    for path in ("tasks?page=0", "tasks?project_id=oops", "monitoring/api/trend?period=oops"):
        assert (await client.get("/admin/" + path)).status_code == 422
    url = "/admin/projects"
    assert (await client.post(url + "/create", data=csrf | {"name": " "})).status_code == 422
    assert (
        await client.post(url + "/create", data=csrf | {"name": "temporary"})
    ).status_code == 303
    async with database() as db:
        project = await db.scalar(select(Project).where(Project.name == "temporary"))
    headers = {"X-API-Key": project.api_key}
    assert (await client.get("/api/v1/tasks", headers=headers)).status_code == 200
    item = f"{url}/{project.id}"
    assert (await client.get(item + "/edit")).status_code == 200
    assert (await client.post(item + "/regenerate-key", data={})).status_code == 403
    assert (await confirmed(client, item + "/regenerate-key", csrf)).status_code == 303
    assert (await client.get("/api/v1/tasks", headers=headers)).status_code == 401
    assert (await client.post(item + "/edit", data=csrf | {"name": "new"})).status_code == 303
    assert (await confirmed(client, item + "/delete", csrf)).status_code == 303
    async with database() as db:
        assert await db.get(Project, project.id) is None


async def test_monitoring_stream_does_not_hold_a_connection(admin, database):
    client, _ = admin
    cookie = "mp_session=" + client.cookies["mp_session"]
    pool = database.kw["bind"].pool
    path = "/admin/monitoring/sse"
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.2"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "https",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [(b"host", b"example.invalid"), (b"cookie", cookie.encode())],
        "client": ("127.0.0.1", 1234),
        "server": ("example.invalid", 443),
    }
    requests = asyncio.Queue()
    await requests.put({"type": "http.request", "body": b"", "more_body": False})
    received = asyncio.Event()

    async def send(message):
        if message["type"] == "http.response.start":
            assert message["status"] == 200
            assert dict(message["headers"])[b"x-accel-buffering"] == b"no"
            received.set()

    task = asyncio.create_task(app(scope, requests.get, send))
    try:
        await asyncio.wait_for(received.wait(), 3)
        assert pool.checkedout() == 0
    finally:
        await requests.put({"type": "http.disconnect"})
        await asyncio.wait_for(task, 5)
    assert pool.checkedout() == 0 and not worker.event_bus._subscribers


async def test_readiness_requires_worker_and_live_db(client, database, monkeypatch):
    assert (await client.get("/api/v1/health")).status_code == 200
    assert (await client.get("/api/v1/ready")).status_code == 503
    monkeypatch.setattr(worker_state, "running", True)
    monkeypatch.setattr(worker_state, "last_poll", time.monotonic() - 600)
    assert (await client.get("/api/v1/ready")).status_code == 503
    monkeypatch.setattr(worker_state, "last_poll", time.monotonic())
    assert (await client.get("/api/v1/ready")).status_code == 503
    callbacks = CallbackHealth()
    monkeypatch.setattr(worker_state, "callbacks", callbacks)
    assert (await client.get("/api/v1/ready")).status_code == 503
    callbacks.success()
    assert (await client.get("/api/v1/ready")).status_code == 200
    callbacks.last_success -= 31
    assert (await client.get("/api/v1/ready")).status_code == 503
    callbacks.success()
    assert (await client.get("/api/v1/ready")).status_code == 200
    monkeypatch.setattr(database.class_, "execute", AsyncMock(side_effect=OSError("no connection")))
    assert (await client.get("/api/v1/ready")).status_code == 503
    assert (await client.get("/api/v1/health")).status_code == 200


@pytest.mark.parametrize("section", ["smtp-configs", "templates"])
async def test_admin_project_context(admin, project, database, section):
    client, csrf = admin
    async with database() as db:
        other = await project_service.create_project(db, "other")
    path = f"/admin/{section}"
    query = f"?project_id={project.id}"
    listing = await client.get(path + query)
    assert f'href="{path}/create{query}"' in listing.text
    blank = await client.get(path + "/create")
    assert 'value="">请选择项目' in blank.text
    assert f'value="{other.id}" selected' not in blank.text
    page = await client.get(path + "/create" + query)
    assert f'value="{project.id}" selected' in page.text
    assert f'href="{path}{query}"' in page.text
    assert (await client.get(path + f"/create?project_id={uuid.uuid4()}")).status_code == 404
    values = csrf | {"name": "invoice", "subject": "Invoice", "body_html": "<p>Test</p>"}
    if section == "smtp-configs":
        values = csrf | {
            "host": "smtp.invalid",
            "port": "465",
            "transport": "ssl",
            "username": "hello",
            "password": "never-show-this",
            "from_email": "hello@example.com",
        }
    missing = await client.post(path + "/create" + query, data=values)
    assert missing.status_code == 400 and 'id="project_id-error"' in missing.text
    invalid = await client.post(path + "/create", data=values | {"project_id": str(uuid.uuid4())})
    assert invalid.status_code == 409 and "never-show-this" not in invalid.text
    saved = await client.post(
        path + "/create" + query, data=values | {"project_id": str(project.id)}
    )
    assert saved.status_code == 303 and saved.headers["location"] == path + query


async def test_draft_preview_uses_renderer_without_saving(admin):
    client, csrf = admin
    url = "/admin/templates/preview-draft"
    draft = {
        "subject": "收据 {{ order_id }}",
        "body_html": "<h2>{{ name }}</h2>",
        "body_text": "{{ name }}",
        "variables": '{"name":"A&B"}',
    }
    assert (await client.post(url, data=draft)).status_code == 403
    preview = await client.post(url, data=csrf | draft)
    assert preview.status_code == 200
    assert preview.json() == {
        "subject": "收据 ",
        "body_html": "<h2>A&amp;B</h2>",
        "body_text": "A&B",
        "missing": ["order_id"],
    }
    for invalid in [
        {"body_html": "{{ value.__class__ }}"},
        {"variables": "[]"},
        {"subject": "{{ broken"},
    ]:
        response = await client.post(url, data=csrf | draft | invalid)
        assert response.status_code == 422 and response.json()["error"]
    assert (await client.get("/api/v1/templates")).json() == []
    saved = await client.post(
        "/admin/templates/create",
        data=csrf
        | draft
        | {"project_id": str(uuid.uuid4()), "name": "demo", "body_html": "{{ broken"},
    )
    assert saved.status_code == 422 and 'id="body_html-error"' in saved.text
    assert "{{ broken" in saved.text and 'value="demo"' in saved.text


async def test_inactive_default_in_form_preserves_route(admin, configure, project, database):
    client, csrf = admin
    config = await configure()
    values = csrf | {
        "host": "smtp.invalid",
        "port": "465",
        "transport": "ssl",
        "username": "test@example.com",
        "from_email": "test@example.com",
        "is_default": "on",
    }
    url = f"/admin/smtp-configs/{config.id}/edit"
    assert (await client.post(url, data=values)).status_code == 409
    page = await client.post(url, data=values | {"revision": str(config.revision)})
    assert page.status_code == 422 and 'id="is_default-error"' in page.text
    async with database() as db:
        unchanged = await db.get(SmtpConfig, config.id)
        assert unchanged.is_default and unchanged.is_active


async def test_task_filters_timezone_details_and_redirect(
    admin, enqueue, database, project, monkeypatch
):
    client, csrf = admin
    monkeypatch.setattr(session, "display_zone", ZoneInfo("Asia/Shanghai"))
    job = await enqueue(subject="Express _100%", cc_addrs=["A_1@example.com"])
    await enqueue(subject="Express X1000", cc_addrs=["Ab1@example.com"])
    async with database() as db:
        record = await db.get(EmailTask, job.id)
        record.created_at = datetime(2026, 9, 20, 16, 1, tzinfo=timezone.utc)
        await db.commit()
    path = "/admin/tasks"
    for params in [
        {"recipient": "a_1"},
        {"subject": "_100%"},
        {"start": "2026-09-21", "end": "2026-09-21"},
        {"task_id": str(job.id)},
    ]:
        if "recipient" in params or "subject" in params:
            result = await client.post(path + "/search", data=csrf | params)
            assert result.status_code == 303 and "?q=" in result.headers["location"]
            page = await client.get(result.headers["location"])
        else:
            page = await client.get(path, params=params)
        assert (
            page.status_code == 200
            and "Express _100%" in page.text
            and "Express X1000" not in page.text
        )
        assert "2026-09-21 00:01" in page.text and "Asia/Shanghai" in page.text
    for params in [
        {"task_id": "bad"},
        {"start": "2026-09-22", "end": "2026-09-21"},
        {"status": "bad"},
    ]:
        invalid = await client.get(path, params=params)
        assert invalid.status_code == 422 and 'aria-invalid="true"' in invalid.text
    preview = (await client.get(f"{path}/{job.id}/preview")).json()
    assert preview["times"]["任务创建"] == "2026-09-21 00:01:00"
    query = f"?project_id={project.id}&status=pending&page=2"
    response = await confirmed(
        client, f"{path}/{job.id}/cancel{query}&next=https://example.org", csrf
    )
    assert response.status_code == 303 and response.headers["location"] == path + query


async def test_project_keys_masked_reauth_one_at_a_time(admin, project, database, caplog):
    client, csrf = admin
    async with database() as db:
        other = await project_service.create_project(db, "other")
    page = await client.get("/admin/projects")
    assert page.status_code == 200 and project.api_key_hash[:8] in page.text
    for item in (project, other):
        assert item.api_key not in page.text and item.api_key_encrypted not in page.text
    path = f"/admin/projects/{project.id}"
    url = path + "/reveal-key"
    assert (await client.get(url)).status_code == 405
    assert (await client.post(url, data={})).status_code == 403
    wrong = await client.post(url, data=csrf | {"password": "wrong"})
    assert wrong.status_code == 422 and project.api_key not in wrong.text
    data = csrf | {"password": "test-only-admin-password"}
    revealed = await client.post(url, data=data)
    assert revealed.status_code == 200 and revealed.json() == {"key": project.api_key}
    assert revealed.headers["cache-control"] == "no-store" and other.api_key not in revealed.text
    assert str(project.id) in caplog.text and project.api_key not in caplog.text
    assert data["password"] not in caplog.text and other.api_key not in caplog.text
    assert (await confirmed(client, path + "/regenerate-key", csrf)).status_code == 303
    assert (await client.get("/api/v1/tasks")).status_code == 401
    new = (await client.post(url, data=data)).json()["key"]
    assert project.api_key != new and new not in caplog.text
    assert (await client.get("/api/v1/tasks", headers={"X-API-Key": new})).status_code == 200


async def test_expired_admin_links_recover_without_leaking_parameters(admin):
    client, _ = admin
    headers = {"Accept": "text/html"}
    for path, expected in [
        ("/admin/smtp-configs/create?project_id=" + str(uuid.uuid4()), 404),
        ("/admin/tasks?project_id=invalid", 422),
        ("/admin/templates/create?project_id=invalid", 422),
    ]:
        response = await client.get(path, headers=headers)
        assert response.status_code == expected and "请求未完成" in response.text
        assert (
            response.headers["referrer-policy"] == "no-referrer" and "invalid" not in response.text
        )
    response = await client.post(
        "/admin/projects/create", headers=headers, data={"name": "protected"}
    )
    assert response.status_code == 403 and "验证信息已失效" in response.text
    api = await client.get("/api/v1/tasks/no-id", headers=headers)
    assert api.status_code == 422 and "detail" in api.json()


async def test_delete_requires_current_project_confirmation(admin, database, project, enqueue):
    """无脚本首次点击只显示确认页。跨资源复用、数据变化和重放都不能删除。"""
    client, csrf = admin
    task = await enqueue()
    path = f"/admin/projects/{project.id}"
    url = path + "/delete"
    first = await client.post(url, data=csrf)
    assert first.status_code == 200 and "排队 1 封" in first.text
    async with database() as db:
        assert await db.get(Project, project.id)
        assert await db.get(EmailTask, task.id)
    token = re.search('name="_confirmation" value="([^"]+)"', first.text)[1]
    confirmed_form = csrf | {"_confirmation": token}
    assert (await client.post(path + "/regenerate-key", data=confirmed_form)).status_code == 409
    await enqueue()
    assert (await client.post(url, data=confirmed_form)).status_code == 409
    assert (await confirmed(client, url, csrf)).status_code == 303
    assert (await client.post(url, data=confirmed_form)).status_code == 404


async def test_stale_smtp_edit_preserves_new_default(admin, database, configure, project):
    from app.services import smtp_service

    client, csrf = admin
    a = await configure(name="A")
    b = await configure(name="B", is_default=False)
    url = f"/admin/smtp-configs/{a.id}/edit"
    page = await client.get(url)
    version = re.search('name="revision" value="([0-9]+)"', page.text)[1]
    async with database() as db:
        await smtp_service.update_smtp_config(db, b.id, is_default=True)
    changes = csrf | {
        "is_default": "on",
        "is_active": "on",
        "host": a.host,
        "transport": "ssl",
        "username": a.username,
        "port": str(a.port),
        "from_email": a.from_email,
        "name": "renamed-A",
        "revision": version,
    }
    conflict = await client.post(url, data=changes)
    assert (
        conflict.status_code == 409 and "重新加载" in conflict.text and "renamed-A" in conflict.text
    )
    async with database() as db:
        assert (await smtp_service.get_default_config(db, project.id)).id == b.id
        assert (await db.get(SmtpConfig, a.id)).name == "A"


async def test_stale_issue_and_rotation_cannot_replace_key_twice(admin, project):
    client, csrf = admin
    url = f"/admin/projects/{project.id}/sender-key"
    issue = csrf | {"action": "issue"}
    first = await client.post(url, data=issue)
    key = re.search(r"mp_send_[\w-]+", first.text)[0]
    assert (await client.post(url, data=issue)).status_code == 409
    headers = {"X-API-Key": key}
    assert (await client.get("/api/v1/tasks", headers=headers)).status_code == 200
    rotate = csrf | {"action": "rotate"}
    prompt = await client.post(url, data=rotate, headers={"X-Mailpilot-Confirm": "1"})
    body = rotate | {"_confirmation": prompt.json()["confirmation"]}
    result = await client.post(url, data=body)
    new_key = re.search(r"mp_send_[\w-]+", result.text)[0]
    assert (await client.post(url, data=body)).status_code == 409
    assert (await client.get("/api/v1/tasks", headers=headers)).status_code == 401
    assert (await client.get("/api/v1/tasks", headers={"X-API-Key": new_key})).status_code == 200


async def test_session_search_uses_only_opaque_link(admin, enqueue, monkeypatch):
    from app.admin import search

    client, csrf = admin
    path = "/admin/tasks"
    await enqueue(subject="notice-451", bcc_addrs=["hidden_1@example.com"])
    await enqueue(subject="similar", bcc_addrs=["hiddenX1@example.com"])
    reply = await client.post(
        path + "/search", data=csrf | {"recipient": "hidden_1@example.com", "subject": "notice-451"}
    )
    url = reply.headers["location"]
    assert re.fullmatch(r"/admin/tasks\?q=[A-Za-z0-9_-]+", url)
    page = await client.get(url)
    assert "notice-451" in page.text and "similar" not in page.text
    assert not re.search(r'(href|action)="[^"]*(hidden_1|notice-451)', page.text)
    saved = search._searches.copy()
    monkeypatch.setattr(search, "_searches", saved)
    (owner, ref) = next(k for k in saved if k[1] in url)
    expires, recipient, subject = saved.pop((owner, ref))
    saved[("other-session", ref)] = (expires, recipient, subject)
    assert (await client.get(url)).status_code == 400
    saved[(owner, ref)] = (0, recipient, subject)
    saved.move_to_end((owner, ref), last=False)
    assert (await client.get(url)).status_code == 400


async def test_preview_values_survive_errors_without_becoming_template(admin, project):
    client, csrf = admin
    data = csrf | {
        "project_id": str(project.id),
        "name": "greet",
        "subject": "demo",
        "body_html": "{{ bad",
        "example_vars": '{"id":"</textarea>"}',
    }
    url = "/admin/templates/create"
    invalid = await client.post(url, data=data)
    assert invalid.status_code == 422 and "&lt;/textarea&gt;" in invalid.text
    assert (await client.post(url, data=data | {"body_html": "<p>Hello</p>"})).status_code == 303
    assert "textarea" not in (await client.get("/api/v1/templates/greet")).text


async def test_callback_status_counts_and_history(admin, enqueue, database):
    client, _ = admin
    task = await enqueue()
    now = datetime.now(timezone.utc)
    async with database() as db:
        for delivery_round in range(1, 25):
            db.add(
                WebhookEvent(
                    task_id=task.id,
                    delivery_round=delivery_round,
                    status="failed",
                    attempts=1,
                    finished_at=now if delivery_round != 24 else None,
                    last_error="HTTP 410" if delivery_round <= 22 else None,
                )
            )
        await db.commit()
        assert await stats_service.callback_counts(db) == {
            "pending": 1,
            "pending_tasks": 1,
            "failed": 22,
            "failed_tasks": 1,
        }
        _, total = await task_service.list_tasks(db, status="callback_failed")
        assert total == 1
    url = f"/admin/tasks/{task.id}"
    page = (await client.get(url + "/preview?state=callback_failed")).json()
    assert [event["round"] for event in page["callbacks"]] == list(range(22, 2, -1))
    assert page["before_round"] == 3
    tail = (await client.get(url + "/callbacks?before_round=3&state=callback_failed")).json()
    assert [event["round"] for event in tail["callbacks"]] == [2, 1]
    assert tail["before_round"] is None
    pending = (await client.get(url + "/preview?state=callback_pending")).json()
    assert [event["round"] for event in pending["callbacks"]] == [24]


async def test_admin_script_policy_changes_for_every_page(client):
    nonces = set()
    for path in ("/admin/login", "/admin/login"):
        page = await client.get(path)
        policy = page.headers["Content-Security-Policy"]
        nonce = re.search(r'<script nonce="([\w-]+)">', page.text)[1]
        assert "default-src 'none'" in policy and "form-action 'self'" in policy
        scripts = next(s for s in policy.split(";") if "script-src" in s)
        assert f"'nonce-{nonce}'" in scripts and "'unsafe-inline'" not in scripts
        nonces.add(nonce)
    assert len(nonces) == 2
    assert (await client.get("/api/v1/tasks?page=1000000001")).status_code == 422


async def test_admin_round_and_stale_task_actions(admin, database, enqueue, claim):
    client, csrf = admin
    job = await enqueue()
    path = f"/admin/tasks/{job.id}"
    prompt = await client.post(path + "/cancel?status=pending&page=2", data=csrf)
    assert "确认取消投递" in prompt.text and "保留任务" in prompt.text
    assert 'href="/admin/tasks?status=pending&amp;page=2"' in prompt.text
    assert (await client.post(path + "/retry", data=csrf)).status_code == 409
    assert (await client.post(path + "/retry-rejected", data=csrf)).status_code == 409
    assert (await client.post(f"/admin/tasks/{uuid.uuid4()}/cancel", data=csrf)).status_code == 404
    assert (await claim()).id == job.id
    assert (await client.post(path + "/cancel", data=csrf)).status_code == 409
    async with database() as db:
        task = await db.get(EmailTask, job.id)
        task.status = "failed"
        task.claim_id = None
        task.rejected_recipients = {"test@example.com": {"code": 550, "message": "denied"}}
        await db.commit()
    prompt = await client.post(path + "/retry", data=csrf)
    assert "含 1 个永久拒收地址" in prompt.text and "重新选择当前默认通道" in prompt.text
    token = re.search(r'name="_confirmation" value="([^"]+)"', prompt.text)[1]
    body = csrf | {"_confirmation": token, "expected_round": "1"}
    invalid = await client.post(path + "/retry", data=body | {"_confirmation": "tampered"})
    assert invalid.status_code == 409
    again = await client.post(path + "/retry", data=body, headers={"X-Mailpilot-Confirm": "1"})
    assert "confirmation" in again.json()
    assert (await client.post(path + "/retry", data=body)).status_code == 303
    async with database() as db:
        row = await db.get(EmailTask, job.id)
        assert row.delivery_round == 2 and row.status == "pending" and row.queued_at
        row.status = "failed"
        await db.commit()
    assert (await client.post(path + "/retry", data=body)).status_code == 409
    assert (
        await confirmed(client, path + "/retry", csrf | {"expected_round": "2"})
    ).status_code == 303
    assert (await client.post(path + "/cancel", data=csrf)).status_code == 409


async def test_admin_retry_rejected_preserves_bcc_only(admin, database, enqueue, configure):
    client, csrf = admin
    cfg = await configure()
    job = await enqueue(smtp_config_id=cfg.id, bcc_addrs=["hidden@example.com"])
    async with database() as db:
        row = await db.get(EmailTask, job.id)
        row.status = "partial"
        row.rejected_recipients = {"hidden@example.com": {"code": 451, "message": "later"}}
        await db.commit()
    path = f"/admin/tasks/{job.id}/retry-rejected"
    page = await client.post(path, data=csrf)
    assert "仅补发 1 个临时拒收地址" in page.text and "hidden@example.com" not in page.text
    assert (await confirmed(client, path, csrf)).status_code == 303
    assert (await client.post(path, data=csrf)).status_code == 409
    async with database() as db:
        original = await db.get(EmailTask, job.id)
        followup = await db.get(EmailTask, original.retry_task_id)
        assert not followup.to_addrs and not followup.cc_addrs
        assert followup.bcc_addrs == ["hidden@example.com"] and followup.smtp_config_id == cfg.id


async def test_legacy_preview_warns_when_snapshot_unavailable(admin, project, database, enqueue):
    client, _ = admin
    assert (await client.get(f"/admin/tasks/{uuid.uuid4()}/preview")).status_code == 404
    async with database() as db:
        template = await template_service.create_template(
            db,
            project.id,
            name="receipt",
            subject="收据 {{ id }}",
            body_html="<p>{{ id }}</p>",
        )
    job = await enqueue(template_id="receipt", template_vars={"id": "A12"}, body_text=None)
    path = f"/admin/tasks/{job.id}/preview"
    original = (await client.get(path)).json()
    assert original["type"] == "ok" and original["subject"] == "收据 A12"
    async with database() as db:
        await template_service.update_template(db, template.id, subject="收据变更 {{ id }}")
    updated = (await client.get(path)).json()
    assert updated["type"] == "modified" and "warning" in updated
    async with database() as db:
        await template_service.update_template(db, template.id, subject="{{ broken")
    invalid = (await client.get(path)).json()
    assert invalid["type"] == "invalid" and invalid["body_html"] is None
    async with database() as db:
        assert await template_service.delete_template(db, template.id)
        await template_service.create_template(
            db, project.id, name="receipt", subject="不可替代原件", body_html="<p>new</p>"
        )
    deleted = (await client.get(path)).json()
    assert deleted["type"] == "deleted" and deleted["body_html"] is None


async def test_event_stream_delivers_and_releases_subscription(admin, database):
    from app.admin.monitoring import monitoring_sse
    from app.worker.events import SendEvent, event_bus

    async with database() as db:
        request = AsyncMock()
        request.is_disconnected.side_effect = [False, True]
        response = await monitoring_sse(request, admin=admin, db=db)
        stream = response.body_iterator
        assert await anext(stream) == ": connected\n\n"
        assert len(event_bus._subscribers) == 1 and not db.in_transaction()
        await event_bus.publish(
            SendEvent("task-test", "project-test", "qa@example.org", "demo", "partial")
        )
        item = await anext(stream)
        assert item.startswith("event: send_event") and "task-test" in item
        with pytest.raises(StopAsyncIteration):
            await anext(stream)
        assert not event_bus._subscribers


async def test_monitor_status_and_readiness_share_heartbeat(admin, monkeypatch):
    client, _ = admin
    callbacks = CallbackHealth()
    callbacks.success()
    monkeypatch.setattr(worker_state, "running", True)
    monkeypatch.setattr(worker_state, "callbacks", callbacks)
    for delay, expected in [(None, False), (600, False), (1, True)]:
        monkeypatch.setattr(worker_state, "last_poll", time.monotonic() - delay if delay else None)
        status = (await client.get("/admin/monitoring/api/worker-status")).json()
        assert status["running"] and status["poll_healthy"] == expected
        assert (status["poll_age"] is None) == (delay is None)
        check = await client.get("/api/v1/ready")
        assert check.status_code == (200 if expected else 503)
        assert check.headers["cache-control"] == "no-store"
    assert (await client.get("/api/v1/tasks")).headers["cache-control"] == "no-store"


async def test_session_search_isolation_cleanup_and_logout(admin, monkeypatch):
    from collections import OrderedDict

    from itsdangerous import TimestampSigner

    from app.admin import search

    client, csrf = admin
    monkeypatch.setattr(search, "_searches", OrderedDict())
    monkeypatch.setattr(search, "_cleanup", None)
    monkeypatch.setattr(TimestampSigner, "get_timestamp", lambda self: 1700000000)
    sessions = []
    for _ in range(2):
        response = await client.post(
            "/admin/login", data={"username": "operator", "password": "test-only-admin-password"}
        )
        cookie = response.cookies["mp_session"]
        csrf = {"_csrf_token": generate_csrf_token(cookie)}
        sessions.append(cookie)
        link = await client.post(
            "/admin/tasks/search", data=csrf | {"recipient": "private@example.com"}
        )
        assert link.status_code == 303
        if len(sessions) == 1:
            first = link.headers["location"]
    assert sessions[0] != sessions[1]
    assert (await client.get(first)).status_code == 400
    assert len(search._searches) == 2
    assert (await client.post("/admin/logout", data=csrf)).status_code == 303
    assert len(search._searches) == 1
    client.cookies.set("mp_session", sessions[0], domain="test.example", path="/admin")
    assert (await client.get(first)).status_code == 200
    csrf = {"_csrf_token": generate_csrf_token(sessions[0])}
    assert (await client.post("/admin/logout", data=csrf)).status_code == 303
    assert not search._searches and search._cleanup is None


async def test_search_content_expires_without_another_request(admin, monkeypatch):
    from collections import OrderedDict

    from app.admin import search

    client, csrf = admin
    monkeypatch.setattr(search, "_searches", OrderedDict())
    monkeypatch.setattr(search, "_cleanup", None)
    monkeypatch.setattr(search, "SEARCH_TTL", 0.1)
    response = await client.post("/admin/tasks/search", data=csrf | {"subject": "example"})
    assert response.status_code == 303
    async with asyncio.timeout(2):
        while search._searches:
            await asyncio.sleep(0.02)
    assert search._cleanup is None
    assert (await client.get(response.headers["location"])).status_code == 400
