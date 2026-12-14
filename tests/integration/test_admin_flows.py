import asyncio
import time
import uuid
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.admin.csrf import generate_csrf_token
from app.main import app
from app.models import Project, SmtpConfig
from app.services import admin_service
from app.worker import loop as worker
from app.worker.state import worker_state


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
    assert (await client.post(item + "/delete", data=csrf)).status_code == 303
    preview = (await client.get(f"/admin/tasks/{job.id}/preview")).json()
    assert preview["type"] == "snapshot" and preview["body_html"] == "<p>snapshot</p>"
    assert 'sandbox=""' in (await client.get("/admin/tasks")).text
    assert (await client.post(f"/admin/tasks/{job.id}/cancel", data=csrf)).status_code == 303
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
    edit_form = form | {"password": "", "from_name": "", "is_active": "on"}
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
    assert (await client.post(f"{path}/{config['id']}/delete", data=csrf)).status_code == 303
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
    assert (await client.post(item + "/regenerate-key", data=csrf)).status_code == 303
    assert (await client.get("/api/v1/tasks", headers=headers)).status_code == 401
    assert (await client.post(item + "/edit", data=csrf | {"name": "new"})).status_code == 303
    assert (await client.post(item + "/delete", data=csrf)).status_code == 303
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
    assert (await client.get("/api/v1/ready")).status_code == 200
    monkeypatch.setattr(database.class_, "execute", AsyncMock(side_effect=OSError("no connection")))
    assert (await client.get("/api/v1/ready")).status_code == 503
    assert (await client.get("/api/v1/health")).status_code == 200
