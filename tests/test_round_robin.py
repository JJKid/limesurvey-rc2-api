import asyncio
from contextlib import asynccontextmanager

from services import round_robin as module


def test_turns_skip_cancelled_and_empty_surveys_without_holding_unused_slots(monkeypatch):
    async def scenario():
        semaphore = asyncio.Semaphore(1)
        @asynccontextmanager
        async def shared(_):
            async with semaphore:
                yield
        monkeypatch.setattr(module, "server_concurrency_slot", shared)
        rr = module.RoundRobinSlots("server", 1)
        events = []
        release = asyncio.Event()
        started = asyncio.Event()
        async def call(owner, name, blocked=False):
            async with rr.slot(owner):
                events.append(name)
                if blocked:
                    started.set()
                    await release.wait()
        first = asyncio.create_task(call("A", "A1", True))
        await started.wait()
        tasks = [asyncio.create_task(call(owner, name)) for owner, name in
                 [("A", "A2"), ("A", "A3"), ("B", "B1"), ("B", "B2"), ("C", "cancelled")]]
        await asyncio.sleep(0)
        tasks[-1].cancel()
        release.set()
        await asyncio.gather(first, *tasks, return_exceptions=True)
        await rr.drain()
        assert events == ["A1", "A2", "B1", "A3", "B2"]
        assert not rr.queues and not rr.tasks
        # Only A remains: it can use the available slot immediately.
        await call("A", "A4")
        await rr.drain()
        assert events[-1] == "A4"
    asyncio.run(scenario())


def test_multiple_dispatchers_share_global_cap_and_release_after_completion(monkeypatch):
    async def scenario():
        shared_slots = asyncio.Semaphore(3)
        active = peak = 0
        @asynccontextmanager
        async def shared(_):
            async with shared_slots:
                yield
        monkeypatch.setattr(module, "server_concurrency_slot", shared)
        dispatchers = [module.RoundRobinSlots("server", 3) for _ in range(2)]
        async def call(rr, owner):
            nonlocal active, peak
            async with rr.slot(owner):
                active += 1
                peak = max(active, peak)
                await asyncio.sleep(.001)
                active -= 1
        await asyncio.gather(*(call(rr, str(i % 4)) for rr in dispatchers for i in range(20)))
        await asyncio.gather(*(rr.drain() for rr in dispatchers))
        assert peak == 3 and active == 0
    asyncio.run(scenario())


def test_shared_acquisition_failure_reaches_waiter(monkeypatch):
    async def scenario():
        @asynccontextmanager
        async def shared(_):
            raise TimeoutError("no permit")
            yield
        monkeypatch.setattr(module, "server_concurrency_slot", shared)
        rr = module.RoundRobinSlots("server", 2)
        async def call():
            async with rr.slot("A"):
                raise AssertionError("must not run")
        results = await asyncio.gather(*(call() for _ in range(4)), return_exceptions=True)
        await rr.drain()
        assert all(isinstance(result, TimeoutError) for result in results)
    asyncio.run(scenario())


def test_http_imports_reuse_dispatcher_for_the_same_server():
    async def scenario():
        first = module.server_dispatcher("shared", 8)
        assert module.server_dispatcher("shared", 8) is first
        assert module.server_dispatcher("other", 8) is not first
        await module.drain_dispatchers()
    asyncio.run(scenario())
