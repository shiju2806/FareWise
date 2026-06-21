"""Fire-and-forget background task helper.

`asyncio.create_task` returns a task that, if not referenced, can be garbage
collected mid-flight, and any exception it raises is swallowed. This helper
keeps a strong reference until completion and logs failures, so background work
(e.g. stale-while-revalidate cache refreshes) runs reliably without blocking the
request that scheduled it.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Awaitable

logger = logging.getLogger(__name__)

_pending: set[asyncio.Task] = set()


def spawn(coro: Awaitable, *, name: str | None = None) -> asyncio.Task | None:
    """Schedule `coro` to run detached. Returns the Task, or None if no loop
    is running (in which case the coroutine is closed to avoid a warning)."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        # No event loop (e.g. called from sync context) — nothing to schedule.
        if hasattr(coro, "close"):
            coro.close()
        return None

    task = loop.create_task(coro, name=name)
    _pending.add(task)
    task.add_done_callback(_on_done)
    return task


def _on_done(task: asyncio.Task) -> None:
    _pending.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.warning("Background task %s failed: %s", task.get_name(), exc)


def pending_count() -> int:
    return len(_pending)
