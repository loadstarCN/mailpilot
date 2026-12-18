"""短期筛选编号。单进程内只保留最近的搜索，不把邮箱、主题放进 URL 或 Cookie。"""

import asyncio
import secrets
import time
from collections import OrderedDict
from contextvars import Context

from fastapi import HTTPException, Request

MAX_SEARCHES = 512
SEARCH_TTL = 15 * 60
_searches: OrderedDict[tuple[str, str], tuple[float, str, str]] = OrderedDict()
_cleanup: asyncio.TimerHandle | None = None


def _schedule_cleanup() -> None:
    """仅安排最早一项到期的清理，即使用户离开页面也会释放筛选内容。"""
    global _cleanup
    if _cleanup is not None:
        _cleanup.cancel()
        _cleanup = None
    if _searches:
        remaining = next(iter(_searches.values()))[0] - time.monotonic()
        _cleanup = asyncio.get_running_loop().call_later(
            max(remaining, 0.001), _expire, context=Context()
        )


def _expire():
    _prune()
    _schedule_cleanup()


def _prune():
    now = time.monotonic()
    while _searches and next(iter(_searches.values()))[0] <= now:
        _searches.popitem(last=False)


def forget(request: Request) -> None:
    owner = request.state.csrf_token
    for key in list(_searches):
        if key[0] == owner:
            del _searches[key]
    _schedule_cleanup()


def remember(request: Request, recipient: str, subject: str) -> str:
    _prune()
    if (
        len(recipient) > 320
        or len(subject) > 500
        or any(c in recipient + subject for c in "\x00\r\n")
    ):
        raise HTTPException(422, "搜索内容超长或包含无效字符")
    while len(_searches) >= MAX_SEARCHES:
        _searches.popitem(last=False)
    token = secrets.token_urlsafe(20)
    _searches[(request.state.csrf_token, token)] = (
        time.monotonic() + SEARCH_TTL,
        recipient,
        subject,
    )
    _schedule_cleanup()
    return token


def lookup(request: Request, token: str) -> tuple[str, str]:
    _prune()
    cached = _searches.get((request.state.csrf_token, token))
    if not cached:
        raise HTTPException(400, "筛选已过期或不属于当前会话，请重新查询")
    return cached[1], cached[2]
