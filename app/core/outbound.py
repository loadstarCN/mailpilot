"""出站连接统一校验最终地址，禁止校验后交给另一套解析器重新解析。"""

import asyncio
import ipaddress
import socket

import httpx

from ..config import settings


class InvalidDestination(ValueError):
    pass


def _public_ip(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global and not (ip.is_multicast or ip.is_reserved or ip.is_unspecified)


async def _resolve(host: str, port: int):
    if not host or "%" in host or host.lower().rstrip(".") == "localhost":
        raise InvalidDestination("目标地址不允许访问")
    records = await asyncio.get_running_loop().getaddrinfo(
        host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP
    )
    if not records or not all(_public_ip(addr[0]) for *_, addr in records):
        raise InvalidDestination("仅允许连接公网地址")
    return records


def trusted_smtp(host: str, port: int) -> bool:
    endpoint = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
    return endpoint.lower() in {
        item.strip().lower() for item in settings.smtp_trusted_endpoints.split(",")
    }


def validate_smtp_endpoint(host: str, port: int, secure: bool) -> None:
    if trusted_smtp(host, port):
        return
    if not secure or port not in {25, 465, 587, 2525}:
        raise InvalidDestination("请启用 SMTP 加密并使用标准邮件端口，或由管理员许可此目标")
    if host.lower().rstrip(".") == "localhost" or "%" in host:
        raise InvalidDestination("不允许本地 SMTP 地址")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return  # 连接时检查域名实际解析到的全部地址
    if not _public_ip(host):
        raise InvalidDestination("SMTP 内网地址须由管理员明确许可")


async def smtp_connection_options(config) -> dict:
    """返回供 aiosmtplib 立即接管的连接选项，保留原域名进行 TLS 验证。"""
    host, port = config.host, config.port
    validate_smtp_endpoint(host, port, config.use_ssl or config.use_tls)
    options = dict(
        hostname=host,
        use_tls=config.use_ssl,
        start_tls=config.use_tls and not config.use_ssl,
        timeout=settings.smtp_timeout,
    )
    if trusted_smtp(host, port):
        return dict(options, port=port)
    loop = asyncio.get_running_loop()
    last_error = None
    for family, kind, proto, _, addr in await _resolve(host, port):
        sock = socket.socket(family, kind, proto)
        sock.setblocking(False)
        try:
            await loop.sock_connect(sock, addr)
        except OSError as exc:
            sock.close()
            last_error = exc
            continue
        except BaseException:
            sock.close()
            raise
        # 连接成功后由 asyncio 的传输层关闭套接字。再次 close 会打断 TLS 关闭握手。
        return dict(options, sock=sock)
    raise OSError("无法连接 SMTP 服务器") from last_error


def validate_webhook_url(url: str) -> httpx.URL:
    try:
        target = httpx.URL(url)
    except httpx.InvalidURL as exc:
        raise InvalidDestination("无效的回调地址") from exc
    if target.scheme not in {"http", "https"} or target.userinfo or target.fragment:
        raise InvalidDestination("无效的回调地址")
    host = target.raw_host.decode("ascii")
    if not host or "%" in host or host.lower().rstrip(".") == "localhost" or target.port == 0:
        raise InvalidDestination("无效的回调地址")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return target
    if not _public_ip(host):
        raise InvalidDestination("回调仅允许公网地址")
    return target


async def post_webhook(url: str, payload: dict) -> int:
    target = validate_webhook_url(url)
    port = target.port or (443 if target.scheme == "https" else 80)
    host = target.raw_host.decode("ascii")
    addresses = await _resolve(host, port)
    # 一次尝试只对这组已验证的地址发起连接。发送 POST 后的重试由持久化事件控制。
    # 直接使用传输层，不跟随重定向，也不让客户端在 INFO 日志中打印回调路径和参数。
    async with httpx.AsyncHTTPTransport(trust_env=False) as transport:
        for index, (*_, addr) in enumerate(addresses):
            try:
                request = httpx.Request(
                    "POST",
                    target.copy_with(host=addr[0]),
                    json=payload,
                    headers={"Host": target.netloc.decode("ascii")},
                    extensions={"sni_hostname": host, "timeout": httpx.Timeout(10).as_dict()},
                )
                response = await transport.handle_async_request(request)
                try:
                    return response.status_code
                finally:
                    await response.aclose()
            except httpx.ConnectError:
                if index + 1 == len(addresses):
                    raise
    raise InvalidDestination("回调地址解析失败")
