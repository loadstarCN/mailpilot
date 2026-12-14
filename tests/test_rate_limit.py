"""
限流功能测试脚本

测试流程：
1. 启动线程化 fake SMTP 服务器 (127.0.0.1:2525)
2. 通过 API 创建一个 max_per_hour=2 的 SMTP 配置
3. 逐封发送 3 封邮件，每封等待处理完毕后再发下一封
4. 验证前 2 封成功发送，第 3 封因限流被拦截

用法: python tests/test_rate_limit.py
前提: 在独立测试服务中许可 127.0.0.1:2525 并设置 MAILPILOT_TEST_API_KEY
"""

import os
import socket
import socketserver
import sys
import threading
import time

import httpx

BASE_URL = "http://localhost:8000"

FAKE_SMTP_HOST = "127.0.0.1"
FAKE_SMTP_PORT = 2525


# ── 线程化 Fake SMTP 服务器 ───────────────────────────────────


class SMTPRequestHandler(socketserver.StreamRequestHandler):
    """简单的 SMTP 协议处理器，接受所有邮件并丢弃"""

    def handle(self):
        try:
            self._send(b"220 fake.smtp ESMTP ready\r\n")

            while True:
                line = self.rfile.readline()
                if not line:
                    break
                text = line.decode(errors="replace").strip()
                if not text:
                    continue

                cmd = text.split()[0].upper()

                if cmd in ("EHLO", "HELO"):
                    self._send(b"250-fake.smtp\r\n")
                    self._send(b"250-AUTH LOGIN PLAIN\r\n")
                    self._send(b"250 OK\r\n")

                elif cmd == "AUTH":
                    rest = text.upper()[5:].strip()
                    if rest.startswith("LOGIN"):
                        self._send(b"334 VXNlcm5hbWU6\r\n")
                        self.rfile.readline()  # base64 username
                        self._send(b"334 UGFzc3dvcmQ6\r\n")
                        self.rfile.readline()  # base64 password
                    self._send(b"235 Authentication successful\r\n")

                elif cmd == "MAIL":
                    self._send(b"250 OK\r\n")

                elif cmd == "RCPT":
                    self._send(b"250 OK\r\n")

                elif cmd == "DATA":
                    self._send(b"354 End data with <CR><LF>.<CR><LF>\r\n")
                    while True:
                        data_line = self.rfile.readline()
                        if not data_line:
                            return
                        if data_line in (b".\r\n", b".\n"):
                            break
                    self.server.email_count += 1
                    count = self.server.email_count
                    print(f"  [Fake SMTP] 邮件已接收并丢弃 [共 {count} 封]")
                    self._send(f"250 OK: queued as fake-{count}\r\n".encode())

                elif cmd == "RSET":
                    self._send(b"250 OK\r\n")

                elif cmd == "NOOP":
                    self._send(b"250 OK\r\n")

                elif cmd == "QUIT":
                    self._send(b"221 Bye\r\n")
                    break

                else:
                    self._send(b"500 Unknown command\r\n")
        except Exception as e:
            print(f"  [Fake SMTP] 连接处理异常: {e}")

    def _send(self, data: bytes):
        self.wfile.write(data)
        self.wfile.flush()


class ThreadedSMTPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True
    email_count = 0


# ── 测试步骤 ─────────────────────────────────────────────────


def create_smtp_config(client: httpx.Client) -> str:
    """创建一个 max_per_hour=2 的 SMTP 配置"""
    resp = client.post(
        f"{BASE_URL}/api/v1/config/smtp",
        json={
            "name": "限流测试SMTP",
            "host": FAKE_SMTP_HOST,
            "port": FAKE_SMTP_PORT,
            "username": "test@example.com",
            "password": "test123",
            "use_tls": False,
            "use_ssl": False,
            "from_email": "test@example.com",
            "from_name": "限流测试",
            "max_per_hour": 2,
            "is_default": False,
        },
    )
    if resp.status_code != 201:
        print(f"  创建 SMTP 配置失败: {resp.status_code} {resp.text}")
        sys.exit(1)
    config = resp.json()
    config_id = config["id"]
    print(f"[2/5] SMTP 配置已创建: id={config_id}, max_per_hour=2")
    return config_id


def send_one(client: httpx.Client, smtp_config_id: str, index: int) -> str:
    """发送 1 封邮件，返回 task_id"""
    resp = client.post(
        f"{BASE_URL}/api/v1/send",
        json={
            "to": [f"user{index}@example.com"],
            "subject": f"限流测试邮件 #{index}",
            "body_text": f"这是第 {index} 封测试邮件",
            "smtp_config": smtp_config_id,
        },
    )
    resp.raise_for_status()
    data = resp.json()
    task_id = data["task_id"]
    print(f"  邮件 #{index} 已提交: task_id={task_id}")
    return task_id


def wait_for_task(client: httpx.Client, task_id: str, max_wait: int = 30) -> dict:
    """等待单个任务处理完毕"""
    start = time.time()
    while time.time() - start < max_wait:
        resp = client.get(f"{BASE_URL}/api/v1/tasks/{task_id}")
        task = resp.json()
        if task["status"] not in ("pending", "processing"):
            return task
        time.sleep(0.5)
    # 超时返回当前状态
    resp = client.get(f"{BASE_URL}/api/v1/tasks/{task_id}")
    return resp.json()


def print_results(results: list[dict]):
    """打印并验证结果"""
    print("\n[5/5] 结果验证:")
    print("=" * 60)

    sent_count = 0
    rate_limited = False

    for i, task in enumerate(results, 1):
        status = task["status"]
        error = task.get("error") or ""
        to = task["to_addrs"][0] if task.get("to_addrs") else "?"
        icon = {"sent": "OK", "retry": "!!", "failed": "XX"}.get(status, "??")

        print(f"  [{icon}] 邮件 #{i}  →  {to}")
        print(f"       状态: {status}    重试: {task['retry_count']}/{task['max_retries']}")
        if error:
            print(f"       错误: {error}")

        if status == "sent":
            sent_count += 1
        if "限制" in error or "limit" in error.lower():
            rate_limited = True

    print("=" * 60)

    if sent_count == 2 and rate_limited:
        print("\n  [PASS] 限流功能正常！前 2 封发送成功，第 3 封被限流拦截。")
        return True
    elif sent_count == 3:
        print("\n  [FAIL] 限流未生效！3 封邮件全部发送成功。")
    elif sent_count < 2:
        print(f"\n  [WARN] 异常：只有 {sent_count} 封发送成功，请检查 SMTP 配置。")
    else:
        print(f"\n  [INFO] 部分结果：{sent_count} 封发送成功，限流标记: {rate_limited}")

    return False


def cleanup(client: httpx.Client, task_ids: list[str]):
    """取消仍在等待的任务"""
    for tid in task_ids:
        resp = client.get(f"{BASE_URL}/api/v1/tasks/{tid}")
        task = resp.json()
        if task["status"] in ("pending", "retry"):
            client.post(f"{BASE_URL}/api/v1/tasks/{tid}/cancel")


def main():
    api_key = os.environ["MAILPILOT_TEST_API_KEY"]
    print("=" * 60)
    print("  Mailpilot 限流功能测试")
    print("=" * 60)

    # 启动线程化 fake SMTP 服务器（避免 Windows asyncio 兼容问题）
    address = (FAKE_SMTP_HOST, FAKE_SMTP_PORT)
    with ThreadedSMTPServer(address, SMTPRequestHandler) as smtp_server:
        smtp_thread = threading.Thread(target=smtp_server.serve_forever, daemon=True)
        smtp_thread.start()
        try:
            with socket.create_connection(address, timeout=2) as sock:
                if not sock.recv(1024).startswith(b"220"):
                    raise SystemExit("Fake SMTP 未就绪")
                sock.sendall(b"QUIT\r\n")
                sock.recv(1024)
            print(f"[1/5] Fake SMTP 服务器已启动 {FAKE_SMTP_HOST}:{FAKE_SMTP_PORT}")

            headers = {"X-API-Key": api_key}
            with httpx.Client(timeout=10, headers=headers, trust_env=False) as client:
                client.get(f"{BASE_URL}/api/v1/ready").raise_for_status()
                smtp_config_id = create_smtp_config(client)
                results = []
                task_ids = []
                try:
                    for i in range(1, 4):
                        tid = send_one(client, smtp_config_id, i)
                        task_ids.append(tid)
                        results.append(wait_for_task(client, tid))
                    if not print_results(results) or smtp_server.email_count != 2:
                        raise SystemExit(1)
                finally:
                    cleanup(client, task_ids)
                    client.put(
                        f"{BASE_URL}/api/v1/config/smtp/{smtp_config_id}",
                        json={"is_active": False},
                    ).raise_for_status()
        finally:
            smtp_server.shutdown()
            smtp_thread.join()


if __name__ == "__main__":
    main()
