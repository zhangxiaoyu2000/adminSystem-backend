# -*- coding: utf-8 -*-
"""事件总线：多个 SSE 订阅者各自持有 asyncio.Queue，广播解耦"""
import asyncio
from typing import Any, Dict, List


class EventBus:
    """内存事件总线：多个 SSE 订阅者各自持有 asyncio.Queue"""

    def __init__(self):
        self.subscribers: List[asyncio.Queue] = []
        self.lock = asyncio.Lock()

    async def subscribe(self) -> asyncio.Queue:
        q = asyncio.Queue(maxsize=100)
        async with self.lock:
            self.subscribers.append(q)
        return q

    async def unsubscribe(self, q: asyncio.Queue):
        async with self.lock:
            if q in self.subscribers:
                self.subscribers.remove(q)

    async def publish(self, event: Dict[str, Any]):
        async with self.lock:
            dead = []
            for q in self.subscribers:
                try:
                    q.put_nowait(event)
                except asyncio.QueueFull:
                    dead.append(q)
            for q in dead:
                self.subscribers.remove(q)

    def subscriber_count(self) -> int:
        return len(self.subscribers)
