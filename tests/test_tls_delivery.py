"""真实 TLS，临时证书和只监听回环地址的丢弃式接收器。"""

import asyncio
import socket
import ssl
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from app.config import settings
from app.core import outbound
from app.services import smtp_service
from app.worker.sender import send_email
from tests.conftest import make_smtp_config

HOST = "sink.example.invalid"


@pytest.fixture
def tls_server(monkeypatch, tmp_path):
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, HOST)])
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=10))
        .not_valid_after(now + timedelta(hours=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(HOST)]), critical=False)
        .sign(key, hashes.SHA256())
    )
    pem = tmp_path / "sink.pem"
    pem.write_bytes(
        cert.public_bytes(serialization.Encoding.PEM)
        + key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(pem)
    default_context = ssl.create_default_context

    def trust_test_certificate(*args, **kwargs):
        trusted = default_context(*args, **kwargs)
        trusted.load_verify_locations(cadata=cert.public_bytes(serialization.Encoding.PEM).decode())
        return trusted

    monkeypatch.setattr(ssl, "create_default_context", trust_test_certificate)
    monkeypatch.setattr(settings, "smtp_trusted_endpoints", "")
    monkeypatch.setattr(settings, "smtp_timeout", 5)

    @asynccontextmanager
    async def serve(handler, implicit):
        pending = []

        async def run(reader, writer):
            try:
                await handler(reader, writer, context)
            finally:
                writer.close()
                await writer.wait_closed()

        def connected(reader, writer):
            pending.append(asyncio.create_task(run(reader, writer)))

        server = await asyncio.start_server(
            connected, "127.0.0.1", 0, ssl=context if implicit else None
        )
        port = server.sockets[0].getsockname()[1]

        async def local_test_records(host, requested_port):
            assert host == HOST and requested_port in (443, 465, 587, port)
            return [
                (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", port))
            ]

        monkeypatch.setattr(outbound, "_resolve", local_test_records)
        async with server:
            try:
                yield port
            finally:
                await asyncio.wait_for(asyncio.gather(*pending), timeout=5)

    return serve


@pytest.mark.parametrize("implicit", [True, False])
async def test_smtp_probe_and_send_with_verified_hostname(implicit, tls_server):
    commands = []
    messages = []

    async def sink(reader, writer, context):
        writer.write(b"220 local.test ESMTP\r\n")
        while line := await reader.readline():
            command = line.split()[0].upper()
            commands.append(command)
            if command == b"EHLO":
                writer.write(b"250-local.test\r\n")
                if not writer.get_extra_info("ssl_object"):
                    writer.write(b"250-STARTTLS\r\n")
                writer.write(b"250 AUTH PLAIN\r\n")
            elif command == b"STARTTLS":
                writer.write(b"220 go ahead\r\n")
                await writer.start_tls(context)
            elif command == b"AUTH":
                assert writer.get_extra_info("ssl_object") is not None
                writer.write(b"235 authenticated\r\n")
            elif command == b"RCPT" and b"denied@" in line:
                writer.write(b"550 refused\r\n")
            elif command == b"DATA":
                writer.write(b"354 send data\r\n")
                messages.append(await reader.readuntil(b"\r\n.\r\n"))
                writer.write(b"250 queued\r\n")
            elif command == b"QUIT":
                writer.write(b"221 goodbye\r\n")
                break
            else:
                assert command in {b"MAIL", b"RCPT", b"RSET"}
                writer.write(b"250 ok\r\n")
            await writer.drain()

    config = make_smtp_config(
        host=HOST,
        port=465 if implicit else 587,
        use_ssl=implicit,
        use_tls=not implicit,
        password=smtp_service._crypto.encrypt("temporary"),
    )
    db = SimpleNamespace(
        get=AsyncMock(return_value=config), expunge=MagicMock(), rollback=AsyncMock()
    )
    async with tls_server(sink, implicit):
        assert await smtp_service.test_connection(db, config.id) == (True, "连接成功")
        refused = await send_email(
            config,
            ["test@example.com", "denied@example.com"],
            "test",
            body_text="message",
            bcc_addrs=["private@example.com"],
            task_id=uuid.uuid4(),
        )
    assert commands.count(b"STARTTLS") == (0 if implicit else 2)
    assert commands.count(b"AUTH") == commands.count(b"QUIT") == 2
    assert len(messages) == 1 and b"private@example.com" not in messages[0]
    assert refused == {"denied@example.com": {"code": 550, "message": "refused"}}


async def test_https_notification_uses_checked_ip_and_original_tls_name(tls_server):
    received = []

    async def sink(reader, writer, context):
        header = await reader.readuntil(b"\r\n\r\n")
        assert writer.get_extra_info("ssl_object") is not None
        size = int(
            next(
                line.split(b":")[1]
                for line in header.splitlines()
                if line.lower().startswith(b"content-length:")
            )
        )
        received.append((header, await reader.readexactly(size)))
        writer.write(b"HTTP/1.1 204 No Content\r\nConnection: close\r\n\r\n")
        await writer.drain()

    async with tls_server(sink, True) as port:
        code = await outbound.post_webhook(f"https://{HOST}:{port}/callback", {"status": "sent"})
    assert code == 204 and len(received) == 1
    headers, payload = received[0]
    assert headers.startswith(b"POST /callback HTTP/1.1")
    assert f"Host: {HOST}:{port}".encode() in headers and b"sent" in payload
