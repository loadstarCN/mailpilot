import asyncio
import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from app.config import settings
from app.core import outbound
from app.services import smtp_service
from app.worker import loop as worker
from tests.conftest import make_smtp_config


@pytest.fixture(autouse=True)
def clear_trust(monkeypatch):
    monkeypatch.setattr(settings, "smtp_trusted_endpoints", "")


def dns_records(*addresses):
    return [
        (
            socket.AF_INET6 if ":" in a else socket.AF_INET,
            socket.SOCK_STREAM,
            socket.IPPROTO_TCP,
            "",
            (a, 443),
        )
        for a in addresses
    ]


@pytest.mark.parametrize(
    "host",
    [
        "127.0.0.1",
        "localhost",
        "10.0.0.2",
        "169.254.1.1",
        "0.0.0.0",
        "224.0.0.1",
        "::1",
        "fd00::1",
        "::ffff:127.0.0.1",
        "fe80::1",
    ],
)
def test_nonpublic_smtp_addresses_require_explicit_permission(host):
    with pytest.raises(outbound.InvalidDestination):
        outbound.validate_smtp_endpoint(host, 465, True)


async def test_every_address_must_be_public(monkeypatch):
    resolver = AsyncMock(return_value=dns_records("93.184.216.34", "fd00::1"))
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolver)
    with pytest.raises(outbound.InvalidDestination):
        await outbound.post_webhook("https://mail.example/notify", {})
    with pytest.raises(outbound.InvalidDestination):
        await outbound.smtp_connection_options(make_smtp_config())


async def test_smtp_uses_checked_socket_and_original_tls_hostname(monkeypatch):
    loop = asyncio.get_running_loop()
    records = dns_records("93.184.216.34")
    resolver = AsyncMock(return_value=records)
    connect = AsyncMock()
    monkeypatch.setattr(loop, "getaddrinfo", resolver)
    monkeypatch.setattr(loop, "sock_connect", connect)
    options = await outbound.smtp_connection_options(make_smtp_config())
    with options["sock"] as sock:
        assert sock.fileno() >= 0
        connect.assert_awaited_once_with(sock, records[0][-1])
        assert options["hostname"] == "smtp.example.com" and "port" not in options
        assert options["start_tls"] and not options["use_tls"]
    assert sock.fileno() == -1
    assert resolver.await_count == 1


async def test_trust_exceptions_match_host_and_port(monkeypatch):
    monkeypatch.setattr(settings, "smtp_trusted_endpoints", "127.0.0.1:2525, [::1]:2525")
    for host in ("127.0.0.1", "::1"):
        outbound.validate_smtp_endpoint(host, 2525, False)
        with pytest.raises(outbound.InvalidDestination):
            outbound.validate_smtp_endpoint(host, 587, True)
    with pytest.raises(outbound.InvalidDestination):
        outbound.validate_smtp_endpoint("smtp.example.com", 587, False)
    with pytest.raises(outbound.InvalidDestination):
        outbound.validate_smtp_endpoint("smtp.example.com", 8000, True)


@pytest.mark.parametrize(("ssl", "start"), [(False, True), (True, False)])
async def test_smtp_probe_matches_sender_and_closes_on_failure(monkeypatch, ssl, start):
    config = make_smtp_config(host="smtp.invalid", port=465, use_ssl=ssl, use_tls=start)
    monkeypatch.setattr(settings, "smtp_trusted_endpoints", "smtp.invalid:465")
    monkeypatch.setattr(smtp_service._crypto, "decrypt", lambda _: "temporary")
    db = SimpleNamespace(
        get=AsyncMock(return_value=config), expunge=MagicMock(), rollback=AsyncMock()
    )
    smtp = MagicMock()
    smtp.connect = AsyncMock()
    smtp.login = AsyncMock()
    smtp.quit = AsyncMock()
    factory = MagicMock(return_value=smtp)
    monkeypatch.setattr(smtp_service.aiosmtplib, "SMTP", factory)
    ok, _ = await smtp_service.test_connection(db, config.id)
    assert ok
    options = await outbound.smtp_connection_options(config)
    factory.assert_called_once_with(**options)
    assert options["use_tls"] is ssl and options["start_tls"] is start
    smtp.starttls.assert_not_called()
    smtp.close.assert_called_once()
    smtp.login.side_effect = RuntimeError("temporary")
    ok, message = await smtp_service.test_connection(db, config.id)
    assert not ok and "temporary" not in message
    assert smtp.close.call_count == 2
    assert db.rollback.await_count == 2


async def test_callback_is_pinned_and_does_not_follow_redirects(monkeypatch, caplog):
    resolver = AsyncMock(return_value=dns_records("93.184.216.34"))
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolver)
    response = httpx.Response(302, headers={"Location": "https://different.example"})
    send = AsyncMock(return_value=response)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    await worker._notify_webhook(
        "https://test.example:8443/private?token=demo",
        "id-1",
        "sent",
        event_id="abc",
        delivery_round=1,
    )
    assert resolver.await_count == send.await_count == 1
    req = send.await_args.args[0]
    assert req.url.host == "93.184.216.34" and req.url.port == 8443
    assert req.headers["Host"] == "test.example:8443"
    assert req.extensions["sni_hostname"] == "test.example"
    assert response.is_closed and "HTTP 302" in caplog.text
    assert "private" not in caplog.text and "token" not in caplog.text


async def test_failed_webhook_is_reported_without_url(monkeypatch, caplog):
    notify = AsyncMock(side_effect=[503, httpx.ReadTimeout("confidential")])
    monkeypatch.setattr(worker, "post_webhook", notify)
    for i in range(2):
        await worker._notify_webhook(
            "https://example.com/confidential", str(i), "failed", event_id="abc", delivery_round=1
        )
    assert "HTTP 503" in caplog.text and "ReadTimeout" in caplog.text
    assert "confidential" not in caplog.text


async def test_failed_socket_setup_releases_all_candidates(monkeypatch):
    loop = asyncio.get_running_loop()
    records = dns_records("93.184.216.34", "93.184.216.35")
    monkeypatch.setattr(loop, "getaddrinfo", AsyncMock(return_value=records))
    connect = AsyncMock(side_effect=OSError("offline"))
    monkeypatch.setattr(loop, "sock_connect", connect)
    with pytest.raises(OSError):
        await outbound.smtp_connection_options(make_smtp_config())
    assert connect.await_count == 2
    assert all(call.args[0].fileno() == -1 for call in connect.await_args_list)
