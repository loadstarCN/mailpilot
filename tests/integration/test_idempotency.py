import asyncio
import uuid

import pytest
from sqlalchemy import func, select

from app.models import EmailTask, SubmissionKey
from app.services import project_service

BODY = {"to": ["one@example.com"], "subject": "notice", "body_text": "test"}
HEADERS = {"Idempotency-Key": "order-72403/receipt"}
SEND = "/api/v1/send"


async def test_concurrent_requests_share_a_task(client, database):
    responses = await asyncio.gather(
        *(client.post(SEND, json=BODY, headers=HEADERS) for _ in range(12))
    )
    assert all(response.status_code == 200 for response in responses)
    ids = {response.json()["task_id"] for response in responses}
    assert len(ids) == 1
    async with database() as db:
        assert await db.scalar(select(func.count(EmailTask.id))) == 1
        record = await db.scalar(select(SubmissionKey))
        assert record.key_hash != HEADERS["Idempotency-Key"] and str(record.task_id) in ids
    assert (
        await client.post(SEND, json=BODY | {"priority": 0}, headers=HEADERS)
    ).json() == responses[0].json()
    assert (
        await client.post(SEND, json=BODY | {"body_text": "updated"}, headers=HEADERS)
    ).status_code == 409
    assert (
        await client.post(
            SEND + "/template", json={"template": "invoice", "to": BODY["to"]}, headers=HEADERS
        )
    ).status_code == 409
    assert (await client.post("/api/v1/tasks/" + ids.pop() + "/cancel")).status_code == 200
    replay = (await client.post(SEND, json=BODY, headers=HEADERS)).json()
    assert replay["task_id"] == responses[0].json()["task_id"] and replay["status"] == "cancelled"


async def test_separate_projects_no_header_and_failed_requests(client, database):
    invalid = await client.post(
        SEND, json=BODY | {"smtp_config": str(uuid.uuid4())}, headers=HEADERS
    )
    assert invalid.status_code == 400
    async with database() as db:
        assert await db.scalar(select(SubmissionKey)) is None
        other = await project_service.create_project(db, "other")
    ids = set()
    for headers in [HEADERS, HEADERS | {"X-API-Key": other.api_key}, {}, {}]:
        response = await client.post(SEND, json=BODY, headers=headers)
        assert response.status_code == 200
        ids.add(response.json()["task_id"])
    assert len(ids) == 4
    async with database() as db:
        assert await project_service.delete_project(db, other.id)
        assert await db.scalar(select(func.count(SubmissionKey.key_hash))) == 1


async def test_replay_template_uses_original_even_after_delete(client, database):
    payload = {"to": BODY["to"], "template": "order", "variables": {"n": 17, "user": "A&B"}}

    async def post(variables):
        return await client.post(
            SEND + "/template", json=payload | {"variables": variables}, headers=HEADERS
        )

    assert (await post(payload["variables"])).status_code == 404
    created = await client.post(
        "/api/v1/templates",
        json={"name": "order", "subject": "No {{ n }}", "body_html": "{{ user }}"},
    )
    assert created.status_code == 201
    a, b = await asyncio.gather(post(payload["variables"]), post({"user": "A&B", "n": 17}))
    assert a.status_code == b.status_code == 200 and a.json() == b.json()
    assert (await client.delete("/api/v1/templates/order")).status_code in (200, 204)
    after = await post(payload["variables"])
    assert after.status_code == 200 and after.json() == a.json()
    assert (await post({"user": "someone else"})).status_code == 409
    async with database() as db:
        task = await db.get(EmailTask, uuid.UUID(a.json()["task_id"]))
        assert task.body_html == "A&amp;B"


@pytest.mark.parametrize("keys", [[""], ["a b"], ["x" * 129], ["a", "b"]])
async def test_invalid_or_repeated_keys(client, keys):
    response = await client.post(
        SEND, json=BODY, headers=[("Idempotency-Key", key) for key in keys]
    )
    assert response.status_code == 422
