import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone


@dataclass
class SendEvent:
    task_id: str
    project_name: str
    to: str
    subject: str
    status: str  # sent / partial / retry / failed / uncertain
    error: str | None = None
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


class EventBus:
    def __init__(self):
        self._subscribers: list[asyncio.Queue] = []
        self._lock = asyncio.Lock()

    async def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=256)
        async with self._lock:
            self._subscribers.append(q)
        return q

    async def unsubscribe(self, q: asyncio.Queue) -> None:
        async with self._lock:
            if q in self._subscribers:
                self._subscribers.remove(q)

    async def publish(self, event: SendEvent) -> None:
        async with self._lock:
            for q in self._subscribers:
                try:
                    q.put_nowait(event)
                except asyncio.QueueFull:
                    pass  # 丢弃，防止慢消费者拖垮系统


event_bus = EventBus()
