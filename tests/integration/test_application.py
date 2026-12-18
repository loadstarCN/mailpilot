import re
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app.admin.csrf import generate_csrf_token
from app.main import app
from app.models import EmailTask, Project
from app.services import admin_service, project_service, stats_service
from app.worker import loop as worker
from tests.integration.conftest import confirmed

TEMPLATE = {
    "name": "order",
    "subject": "Order {{ ref }}",
    "body_html": "<p>{{ ref }}</p>",
    "body_text": "Ref {{ ref }}",
    "description": "test",
}
SMTP = {
    "host": "smtp.invalid",
    "port": 465,
    "use_ssl": True,
    "use_tls": False,
    "username": "demo@example.com",
    "password": "fake",
    "from_email": "sales@example.com",
}


async def test_template_snapshot_validation_and_reactivation(
    smtp_mock, client, configure, claim, database
):
    await configure()
    path = "/api/v1/templates"
    assert (await client.post(path, json=TEMPLATE)).status_code == 201
    assert (await client.post(path, json=TEMPLATE)).status_code == 409
    for state in (False, True):
        change = await client.put(path + "/order", json={"is_active": state})
        assert change.status_code == 200 and change.json()["is_active"] is state
    result = await client.post(
        "/api/v1/send/template",
        json={"to": ["demo@example.com"], "template": "order", "variables": {"ref": "A&B"}},
    )
    assert result.status_code == 200
    claimed = await claim()
    async with database() as db:
        job = await db.get(EmailTask, claimed.id)
        assert job.claim_id == claimed.claim_id
    assert job.subject == "Order A&B"
    assert job.body_text == "Ref A&B" and job.body_html == "<p>A&amp;B</p>"
    cleared = await client.put(path + "/order", json={"body_text": None, "description": None})
    assert cleared.json()["body_text"] is None and cleared.json()["description"] is None
    await client.delete(path + "/order")
    await client.post(path, json={**TEMPLATE, "subject": "Replacement"})
    await worker.process_task(job.id)
    msg = smtp_mock.await_args.args[0]
    assert msg["Subject"] == "Order A&B"
    assert "A&amp;B" in msg.get_body(("html",)).get_content()


@pytest.mark.parametrize(
    "changes",
    [
        {"name": ""},
        {"name": "x" * 101},
        {"subject": "a\nb"},
        {"body_html": "{{ invalid"},
    ],
)
async def test_invalid_template_is_rejected(client, changes):
    response = await client.post("/api/v1/templates", json={**TEMPLATE, **changes})
    assert response.status_code == 422


async def test_smtp_credentials_cannot_follow_unapproved_changes(client):
    path = "/api/v1/config/smtp"
    created = await client.post(path, json=SMTP)
    assert created.status_code == 201
    assert created.json()["use_ssl"] and not created.json()["use_tls"]
    assert "password" not in created.json()
    url = f"{path}/{created.json()['id']}"
    for change in (
        {"host": "new.example.com"},
        {"use_ssl": False},
        {"password": ""},
        {"port": 70000},
        {"max_per_hour": -2},
        {"host": "a" * 256},
    ):
        assert (await client.put(url, json=change)).status_code == 422
    updated = await client.put(url, json={"host": "new.example.com", "password": "another"})
    assert updated.status_code == 200 and updated.json()["host"] == "new.example.com"


@pytest.fixture
async def admin_client(database, client):
    async with database() as db:
        await admin_service.ensure_default_admin(db, "testadmin", "synthetic-review-password")
    login = await client.post(
        "/admin/login",
        data={
            "username": "testadmin",
            "password": "synthetic-review-password",
        },
    )
    assert login.status_code == 303
    return client


async def test_restricted_sender_issue_use_revoke(admin_client, project, database):
    url = f"/admin/projects/{project.id}/sender-key"
    data = {"_csrf_token": generate_csrf_token(admin_client.cookies["mp_session"])}
    page = await admin_client.post(url, data={**data, "action": "issue"})
    assert page.status_code == 200 and page.headers["cache-control"] == "no-store"
    key = re.search(r"mp_send_[\w-]+", page.text).group()
    async with database() as db:
        stored = (await db.get(Project, project.id)).sender_key_hash
        assert stored and stored != key
    headers = {"X-API-Key": key}
    assert (await admin_client.get("/api/v1/templates", headers=headers)).status_code == 403
    assert (
        await admin_client.post("/api/v1/config/smtp", headers=headers, json=SMTP)
    ).status_code == 403
    queued = await admin_client.post(
        "/api/v1/send",
        headers=headers,
        json={"to": ["demo@example.com"], "subject": "test", "body_text": "test"},
    )
    assert queued.status_code == 200
    assert (await admin_client.get("/api/v1/tasks", headers=headers)).status_code == 200
    assert (await confirmed(admin_client, url, {**data, "action": "revoke"})).status_code == 303
    assert (await admin_client.get("/api/v1/tasks", headers=headers)).status_code == 401


async def test_admin_password_rotation_and_pages(admin_client):
    for route in (
        "dashboard",
        "projects",
        "templates",
        "smtp-configs",
        "tasks",
        "monitoring",
        "api-docs",
        "account/change-password",
    ):
        assert (await admin_client.get("/admin/" + route)).status_code == 200
    assert "{{ order_id }}" in (await admin_client.get("/admin/api-docs")).text
    old_cookie = admin_client.cookies["mp_session"]
    url = "/admin/account/change-password"
    data = {
        "_csrf_token": generate_csrf_token(old_cookie),
        "old_password": "synthetic-review-password",
    }
    for bad in ("", "short", "汉" * 25):
        response = await admin_client.post(
            url,
            data={
                **data,
                "new_password": bad,
                "confirm_password": bad,
            },
        )
        assert response.status_code == 200 and "12" in response.text
    response = await admin_client.post(
        url,
        data={
            **data,
            "new_password": "new-review-password",
            "confirm_password": "new-review-password",
        },
    )
    assert response.status_code == 303 and "mp_session" not in admin_client.cookies
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://test.example",
        cookies={"mp_session": old_cookie},
    ) as old_client:
        assert (await old_client.get("/admin/dashboard")).status_code == 303


async def test_cross_project_read_and_cancel(client, database):
    async with database() as db:
        other = await project_service.create_project(db, "other")
        task = EmailTask(project_id=other.id, subject="test", to_addrs=["demo@example.com"])
        db.add(task)
        await db.commit()
        tid = task.id
    assert (await client.get(f"/api/v1/tasks/{tid}")).status_code == 404
    assert (await client.post(f"/api/v1/tasks/{tid}/cancel")).status_code == 400
    async with database() as db:
        assert (await db.get(EmailTask, tid)).status == "pending"


async def test_statistics_distinguish_delivery_from_creation(database, project, configure):
    cfg = await configure()
    now = datetime.now(timezone.utc)
    async with database() as db:
        for i in range(103):
            status = "sent" if i < 101 else ("failed" if i == 101 else "pending")
            db.add(
                EmailTask(
                    project_id=project.id,
                    smtp_config_id=cfg.id,
                    subject="test",
                    to_addrs=["demo@example.com"],
                    status=status,
                    sent_at=now if status == "sent" else None,
                    created_at=now if i else now - timedelta(days=40),
                    processing_at=now + timedelta(seconds=1) if status == "failed" else now,
                )
            )
        await db.commit()
        health = (await stats_service.get_smtp_health(db))[0]
        assert (health["total"], health["success"], health["success_rate"]) == (100, 99, 99.0)
        summary = (await stats_service.get_overview(db, project.id))["today"]
        assert (summary["total"], summary["success"], summary["sent_in_period"]) == (102, 100, 101)
        trend = await stats_service.get_trend(db, "day", project.id)
        assert len(trend) == 24 and sum(row["total"] for row in trend) == 102


@pytest.mark.parametrize("bad_id", ["", "nonsense", "00000000-0000-0000-0000-000000000000"])
async def test_invalid_explicit_smtp_cannot_silently_use_default(client, configure, claim, bad_id):
    await configure()
    response = await client.post(
        "/api/v1/send",
        json={
            "to": ["test@example.com"],
            "subject": "test",
            "body_text": "test",
            "smtp_config": bad_id,
        },
    )
    assert response.status_code == 400 and await claim() is None
