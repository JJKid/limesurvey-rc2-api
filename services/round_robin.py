"""Non-preemptive survey turns; Redis still bounds calls across processes."""
from collections import deque
from contextlib import asynccontextmanager
from contextvars import ContextVar
import asyncio
from weakref import WeakKeyDictionary

from repositories.concurrency_repository import server_concurrency_slot


round_robin: ContextVar = ContextVar("survey_round_robin", default=None)
_dispatchers = WeakKeyDictionary()


def server_dispatcher(server_id, limit):
    servers = _dispatchers.setdefault(asyncio.get_running_loop(), {})
    if server_id not in servers:
        servers[server_id] = RoundRobinSlots(server_id, limit)
    return servers[server_id]


async def drain_dispatchers():
    for dispatcher in _dispatchers.get(asyncio.get_running_loop(), {}).values():
        await dispatcher.drain()


class RoundRobinSlots:
    """One dispatcher for a server in this process, with N permit holders.

    Choose a ready survey only after obtaining the shared permit. Never reserve
    all future turns for the first survey to enqueue its questions.
    """
    def __init__(self, server_id, limit):
        self.server_id, self.limit = server_id, limit
        self.queues = {}
        self.turns = deque()
        self.tasks = set()
        self.grants = 0

    def _take(self):
        while self.turns:
            owner = self.turns.popleft()
            queue = self.queues[owner]
            while queue and queue[0][0].cancelled():
                queue.popleft()
            request = queue.popleft() if queue else None
            if queue:
                self.turns.append(owner)
            else:
                del self.queues[owner]
            if request:
                return request
        return None

    def _start(self):
        pending = sum(len(q) for q in self.queues.values())
        for _ in range(min(pending, self.limit - len(self.tasks))):
            task = asyncio.create_task(self._grant())
            self.tasks.add(task)
            task.add_done_callback(self._done)

    def _done(self, task):
        self.tasks.discard(task)
        if not task.cancelled():
            task.exception()
        self._start()

    async def _grant(self):
        request = None
        try:
            async with server_concurrency_slot(self.server_id):
                request = self._take()
                if request:
                    future, released = request
                    self.grants += 1
                    future.set_result(self.grants)
                    await released.wait()
        except Exception as error:
            request = request or self._take()
            if request and not request[0].done():
                request[0].set_exception(error)

    @asynccontextmanager
    async def slot(self, owner):
        future = asyncio.get_running_loop().create_future()
        released = asyncio.Event()
        if owner not in self.queues:
            self.queues[owner] = deque()
            self.turns.append(owner)
        self.queues[owner].append((future, released))
        self._start()
        try:
            order = await future
            yield order
        finally:
            future.cancel()
            released.set()

    async def drain(self):
        while self.tasks:
            await asyncio.gather(*tuple(self.tasks), return_exceptions=True)
