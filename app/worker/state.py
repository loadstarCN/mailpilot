import time

from ..config import settings


class CallbackHealth:
    """区分内部扫描故障与已正常记录的外部回调失败。"""

    def __init__(self):
        self.last_success: float | None = None
        self.errors = 0

    def success(self):
        self.errors = 0
        self.last_success = time.monotonic()

    @property
    def age(self):
        if self.last_success is None:
            return None
        return max(0, time.monotonic() - self.last_success)

    @property
    def healthy(self):
        # 一次目标请求最多等待 10 秒。允许短时抖动及两个协程同时投递。
        age = self.age
        return age is not None and age < 30


class WorkerState:
    def __init__(self):
        self.running: bool = False
        self.active_count: int = 0
        self.started_at: float | None = None
        self.last_poll: float | None = None
        self.callbacks: CallbackHealth | None = None

    @property
    def poll_age(self) -> float | None:
        if self.last_poll is None:
            return None
        return max(0, time.monotonic() - self.last_poll)

    @property
    def poll_healthy(self) -> bool:
        age = self.poll_age
        limit = max(settings.smtp_timeout + 15, settings.worker_poll_interval * 3)
        return self.running and age is not None and age <= limit

    @property
    def uptime_seconds(self) -> float:
        if self.started_at:
            return time.time() - self.started_at
        return 0


worker_state = WorkerState()
