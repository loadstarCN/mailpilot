"""在服务器本机核验就绪状态、登录页和项目鉴权，不创建发信任务。"""

import hashlib
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]


def probe(client: httpx.Client) -> bool:
    ready = client.get("/api/v1/ready")
    if ready.status_code != 200:
        return False
    payload = ready.json()
    if not isinstance(payload, dict) or payload.get("status") != "ok":
        return False
    login = client.get("/admin/login")
    if not (
        login.status_code == 200
        and "no-store" in login.headers.get("cache-control", "")
        and "script-src" in login.headers.get("content-security-policy", "")
        and 'action="/admin/login"' in login.text
        and 'name="password"' in login.text
        and client.get("/api/v1/tasks").status_code == 401
    ):
        return False
    # 在本机回环端口将关键资产与本次部署的文件逐字节比对，避免旧进程或静态目录错位。
    assets = {
        "static/css/app.css": {"text/css"},
        "static/js/app.js": {"text/javascript", "application/javascript"},
    }
    for name, allowed_types in assets.items():
        expected = (ROOT / name).read_bytes()
        url = f"/{name}?v={hashlib.sha256(expected).hexdigest()[:16]}"
        if f'"{url}"' not in login.text:
            return False
        response = client.get(url)
        media_type = response.headers.get("content-type", "").split(";", 1)[0].lower()
        if response.status_code != 200 or media_type not in allowed_types:
            return False
        if not response.content or response.content != expected:
            return False
    return True


def main() -> None:
    deadline = time.monotonic() + 60
    with httpx.Client(base_url="http://127.0.0.1:8000", timeout=3, trust_env=False) as client:
        while time.monotonic() < deadline:
            try:
                if probe(client):
                    print("服务就绪，登录表单、鉴权、样式与脚本正常")
                    return
            except (httpx.HTTPError, ValueError):
                pass
            time.sleep(2)
    raise SystemExit("服务检查失败，请检查就绪探针、登录页、任务接口、静态文件和服务日志")


if __name__ == "__main__":
    main()
