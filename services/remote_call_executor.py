"""Run synchronous Citric calls without blocking FastAPI's event loop."""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
from typing import Any, Callable, TypeVar
import time
import requests

from core.account_identity import server_concurrency_id
from repositories.concurrency_repository import server_concurrency_slot
from services.concurrency_measurements import measurements, survey_id
from services.round_robin import round_robin, drain_dispatchers


T = TypeVar("T")
_running_calls: set[asyncio.Task] = set()
request_remote_calls: ContextVar[set[asyncio.Task] | None] = ContextVar("request_remote_calls", default=None)


def _discard_completed_call(task: asyncio.Task) -> None:
    """Retain cancelled callers' work until its thread and concurrency slot finish."""
    _running_calls.discard(task)
    if not task.cancelled():
        # The caller may have timed out; retrieve the result's exception as well.
        task.exception()


async def run_remote_call(
    api: Any,
    operation: Callable[..., T],
    *args: Any,
    _local_semaphore=None,
    _attempt: int = 1,
    **kwargs: Any,
) -> T:
    """Keep both slots until HTTP finishes, even if the caller times out.

    Cancelling ``to_thread`` cannot stop requests in its worker thread. Shield
    the operation and slot together so a cancelled HTTP request does not free
    capacity while LimeSurvey is still processing its remote call.
    """
    started = False
    collector = measurements.get()
    underlying = getattr(operation, "func", operation)
    record = {"sid": survey_id.get(), "method": getattr(underlying, "__name__", "call"),
              "attempt": _attempt, "outcome": "ok"}

    async def execute() -> T:
        nonlocal started
        local_acquired = False
        local_start = time.perf_counter()
        try:
            if collector and collector.stop_requested:
                raise asyncio.CancelledError()
            if _local_semaphore is not None:
                await _local_semaphore.acquire()
                local_acquired = True
            shared_start = time.perf_counter()
            record["localWaitMs"] = (shared_start - local_start) * 1000
            dispatcher = round_robin.get()
            slot = dispatcher.slot((api.username, survey_id.get())) if dispatcher else server_concurrency_slot(server_concurrency_id(api))
            async with slot as order:
                if dispatcher:
                    record["dispatchOrder"] = order
                dispatched = time.perf_counter()
                record["sharedWaitMs"] = (dispatched - shared_start) * 1000
                if collector and collector.stop_requested:
                    raise asyncio.CancelledError()
                started = True

                def invoke():
                    record["started"] = time.perf_counter()
                    record["workerWaitMs"] = (record["started"] - dispatched) * 1000
                    try:
                        return operation(*args, **kwargs)
                    finally:
                        record["finished"] = time.perf_counter()
                        record["remoteMs"] = (record["finished"] - record["started"]) * 1000

                return await asyncio.to_thread(invoke)
        except BaseException as exc:
            if isinstance(exc, Exception):
                # Only operational identifiers: never copy API/session/request arguments.
                call_args = (*getattr(operation, 'args', ()), *args)
                context = {"operation": record["method"], "sid": record["sid"], "attempt": _attempt,
                           "stage": "remote-call" if started else "waiting-for-capacity"}
                if record['method'] == 'get_question_properties' and call_args:
                    context['qid'] = str(call_args[0])
                if record['method'] == 'list_questions' and len(call_args) > 1:
                    context['gid'] = str(call_args[1])
                if isinstance(exc, requests.ConnectTimeout):
                    context['stage'] = 'remote-connect'
                elif isinstance(exc, requests.ReadTimeout):
                    context['stage'] = 'remote-read'
                exc.ls_context = context
            record["outcome"] = type(exc).__name__
            if collector is not None and not isinstance(exc, asyncio.CancelledError):
                cause, seen = exc.__cause__ or exc.__context__, {id(exc)}
                record["causeTypes"] = []
                while cause is not None and id(cause) not in seen and len(seen) < 8:
                    seen.add(id(cause))
                    record["causeTypes"].append(type(cause).__name__)
                    cause = cause.__cause__ or cause.__context__
            if collector and collector.stop_on_call_error and not isinstance(exc, asyncio.CancelledError):
                collector.stop_requested = True
            raise
        finally:
            if local_acquired:
                _local_semaphore.release()
            if collector is not None:
                collector.calls.append(record)

    task = asyncio.create_task(execute())
    _running_calls.add(task)
    task.add_done_callback(_discard_completed_call)
    request_calls = request_remote_calls.get()
    if request_calls is not None:
        request_calls.add(task)
        task.add_done_callback(request_calls.discard)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        if not started:
            # A request cancelled while queued must not call LimeSurvey later.
            task.cancel()
        raise


async def drain_remote_calls(calls: set[asyncio.Task] | None = None) -> None:
    """Finish outstanding HTTP calls before changing calibration caps."""
    pending = _running_calls if calls is None else calls
    while pending:
        await asyncio.gather(*tuple(pending), return_exceptions=True)
    if calls is None:
        await drain_dispatchers()
