"""在服务器本机核验就绪状态、登录页和项目鉴权，不创建发信任务。"""

import time

import httpx


def probe(client: httpx.Client) -> bool:
    ready = client.get("/api/v1/ready")
    if ready.status_code != 200 or ready.json().get("status") != "ok":
        return False
    login = client.get("/admin/login")
    return (
        login.status_code == 200
        and 'action="/admin/login"' in login.text
        and 'name="password"' in login.text
        and client.get("/api/v1/tasks").status_code == 401
    )


def main() -> None:
    deadline = time.monotonic() + 60
    with httpx.Client(base_url="http://127.0.0.1:8000", timeout=3, trust_env=False) as client:
        while time.monotonic() < deadline:
            try:
                if probe(client):
                    print("服务就绪，登录表单和项目鉴权正常")
                    return
            except (httpx.HTTPError, ValueError):
                pass
            time.sleep(2)
    raise SystemExit("服务检查失败，请检查就绪探针、登录页、任务接口和服务日志")


if __name__ == "__main__":
    main()
