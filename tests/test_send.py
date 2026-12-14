"""显式运行的本机测试。仅使用隔离项目和指向本机接收器的 SMTP 配置。"""

import os
import uuid

import httpx


def main():
    response = httpx.post(
        "http://127.0.0.1:8000/api/v1/send/template",
        headers={"X-API-Key": os.environ["MAILPILOT_TEST_API_KEY"]},
        json={
            "to": ["test@example.com"],
            "smtp_config": str(uuid.UUID(os.environ["MAILPILOT_TEST_SMTP_ID"])),
            "template": "registration_pending",
            "variables": {
                "username": "张三",
                "email": "test@example.com",
                "support_email": "support@example.com",
            },
        },
        trust_env=False,
    )
    response.raise_for_status()
    print(response.json())


if __name__ == "__main__":
    main()
