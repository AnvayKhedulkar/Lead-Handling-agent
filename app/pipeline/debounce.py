"""Batch messages by phone using a quiet period and a maximum wait.
Serialize each phone’s batches and admin handoff changes with the same lock.
"""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
import logging
from weakref import WeakValueDictionary

from app.whatsapp.inbound import InboundMessage

logger = logging.getLogger(__name__)


@dataclass
class PhoneQueue:
    messages: list[InboundMessage] = field(default_factory=list)
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    first_at: float = 0
    last_at: float = 0
    task: asyncio.Task[None] | None = None


class Debouncer:
    def __init__(
        self,
        handle_batch: Callable[[str, list[InboundMessage]], Awaitable[None]],
        quiet_seconds: float,
        max_seconds: float,
    ) -> None:
        self.handle_batch = handle_batch
        self.quiet_seconds = quiet_seconds
        self.max_seconds = max_seconds
        self.queues: dict[str, PhoneQueue] = {}
        self.locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self.closing = False

    def lock_for(self, phone: str) -> asyncio.Lock:
        lock = self.locks.get(phone)
        if lock is None:
            lock = self.locks[phone] = asyncio.Lock()
        return lock

    def enqueue(self, message: InboundMessage) -> None:
        phone = message.sender.phone
        queue = self.queues.get(phone)
        if queue is None:
            queue = self.queues[phone] = PhoneQueue()
        queue.last_at = asyncio.get_running_loop().time()
        if not queue.messages:
            queue.first_at = queue.last_at
        queue.messages.append(message)
        queue.changed.set()
        if queue.task is None:
            queue.task = asyncio.create_task(self._run(phone, queue))

    async def _run(self, phone: str, queue: PhoneQueue) -> None:
        loop = asyncio.get_running_loop()
        try:
            while queue.messages:
                deadline = self._deadline(queue)
                if not self.closing and deadline > loop.time():
                    queue.changed.clear()
                    try:
                        async with asyncio.timeout_at(deadline):
                            await queue.changed.wait()
                    except TimeoutError:
                        pass
                    continue

                async with self.lock_for(phone):
                    # An admin operation may have held the lock while new messages arrived.
                    if not self.closing and self._deadline(queue) > loop.time():
                        continue
                    # Callbacks keep filling the next batch while this handler is running.
                    messages, queue.messages = queue.messages, []
                    try:
                        await self.handle_batch(phone, messages)
                    except Exception as error:
                        logger.error("Message batch failed (%s)", type(error).__name__)
        finally:
            del self.queues[phone]

    def _deadline(self, queue: PhoneQueue) -> float:
        return min(queue.last_at + self.quiet_seconds, queue.first_at + self.max_seconds)

    async def close(self) -> None:
        self.closing = True
        tasks = []
        for queue in self.queues.values():
            queue.changed.set()
            if queue.task is not None:
                tasks.append(queue.task)
        await asyncio.gather(*tasks)
