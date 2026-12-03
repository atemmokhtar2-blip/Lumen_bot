"""Dedicated asyncio loop thread for Playwright.

Playwright's sync API refuses to run inside a running event loop, and the bot
is async while the agent engine is sync (requests, RQ workers). One private
loop thread with a sync facade works from both.
"""
from __future__ import annotations

import asyncio
import threading
from typing import Any, Coroutine

_lock = threading.Lock()
_loop: asyncio.AbstractEventLoop | None = None
_thread: threading.Thread | None = None


def _ensure() -> asyncio.AbstractEventLoop:
    global _loop, _thread
    with _lock:
        if _loop is not None and _thread is not None and _thread.is_alive():
            return _loop
        loop = asyncio.new_event_loop()
        ready = threading.Event()

        def _run() -> None:
            asyncio.set_event_loop(loop)
            loop.call_soon(ready.set)
            loop.run_forever()

        t = threading.Thread(target=_run, name="lumen-browser-loop", daemon=True)
        t.start()
        ready.wait(5)
        _loop, _thread = loop, t
        return loop


def run(coro: Coroutine[Any, Any, Any], timeout: float = 60.0) -> Any:
    """Run ``coro`` on the browser loop and block for its result."""
    fut = asyncio.run_coroutine_threadsafe(coro, _ensure())
    try:
        return fut.result(timeout)
    except TimeoutError:
        fut.cancel()
        raise
    except Exception:
        raise


def shutdown() -> None:
    global _loop, _thread
    with _lock:
        loop, _loop, _thread = _loop, None, None
    if loop is not None:
        loop.call_soon_threadsafe(loop.stop)
