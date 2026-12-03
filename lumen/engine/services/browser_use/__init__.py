"""Browser automation for the Lumen assistant (Playwright, headless Chromium).

Sync facade over ``BrowserManager`` (which lives on its own asyncio loop thread)
plus the legacy contract used by ``cline_runtime.agent_fs`` and
``multi_agent.roles.critic``: ``browse_url``, ``get_content``, ``click``,
``fill``, ``screenshot``, ``is_playwright_available``.

Network access always goes through ``egress.EgressProxy`` (HTTPS only, public
IPs only, pinned resolution).
"""
from __future__ import annotations

import logging
import threading
from typing import Any

from . import host
from .sessions import BrowserError, BrowserManager, Session

logger = logging.getLogger("lumen.browser")

_mgr: BrowserManager | None = None
_mgr_lock = threading.Lock()


def is_playwright_available() -> bool:
    try:
        import playwright  # noqa: F401
    except Exception:  # noqa: BLE001
        return False
    import glob
    import os
    root = os.getenv("PLAYWRIGHT_BROWSERS_PATH") or os.path.expanduser("~/.cache/ms-playwright")
    return bool(glob.glob(os.path.join(root, "chromium*")))


def manager() -> BrowserManager:
    global _mgr
    with _mgr_lock:
        if _mgr is None:
            _mgr = BrowserManager()
        return _mgr


def _approval_exc():
    from .guard import ApprovalRequired
    return ApprovalRequired


def _call(coro: Any, timeout: float = 60.0) -> dict:
    try:
        return host.run(coro, timeout)
    except BrowserError as exc:
        return {"ok": False, "error": exc.code, "detail": str(exc)[:200]}
    except _approval_exc() as exc:
        return {"ok": False, "error": "approval_required",
                "approval": {"kind": exc.kind, **exc.summary}}
    except TimeoutError:
        return {"ok": False, "error": "browser_timeout"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}:{str(exc)[:160]}"}


# ---- assistant-facing API ---------------------------------------------
def open_session(user_id: int, *, persist: bool = True) -> dict:
    async def _go() -> dict:
        s = await manager().open_session(int(user_id), persist=persist)
        return {"ok": True, "session_id": s.session_id}
    return _call(_go())


def close_session(session_id: str, *, save: bool = True) -> dict:
    async def _go() -> dict:
        await manager().close_session(session_id, save=save)
        return {"ok": True}
    return _call(_go())


def navigate(session_id: str, url: str) -> dict:
    return _call(manager().navigate(session_id, url), 45)


def snapshot(session_id: str) -> dict:
    async def _go() -> dict:
        snap = await manager().snapshot(session_id)
        from .snapshot import render_for_model
        return {"ok": True, "snapshot": snap, "text": render_for_model(snap)}
    return _call(_go(), 30)


def click_ref(session_id: str, ref: str) -> dict:
    return _call(manager().click_ref(session_id, ref), 30)


def live_params(session_id: str, ref: str) -> dict:
    return _call(manager().live_params(session_id, ref), 15)


def click_approved(session_id: str, ref: str) -> dict:
    """Click an element the guard parked. Caller MUST have consumed a HITL grant first."""
    return _call(manager().click_ref(session_id, ref, approved=True), 30)


def fill_ref(session_id: str, ref: str, text: str) -> dict:
    return _call(manager().fill_ref(session_id, ref, text), 30)


def press(session_id: str, key: str) -> dict:
    return _call(manager().press(session_id, key), 20)


def scroll(session_id: str, dy: int = 600) -> dict:
    return _call(manager().scroll(session_id, dy), 20)


def screenshot(session_id: str, path: str | None = None, **kw: Any) -> dict:
    return _call(manager().screenshot(session_id, path, **kw), 30)


def vault_fill(session_id: str, user_id: int, username_ref: str = "", password_ref: str = "") -> dict:
    from .secure_fill import vault_fill as _vf
    return _call(_vf(manager(), session_id, user_id, username_ref, password_ref), 30)


def shutdown() -> None:
    global _mgr
    with _mgr_lock:
        m, _mgr = _mgr, None
    if m is not None:
        try:
            host.run(m.shutdown(), 20)
        except Exception:  # noqa: BLE001
            pass
    host.shutdown()


# ---- legacy contract (agent_fs / critic) ------------------------------
def browse_url(url: str, session_id: str | None = None, work_dir: str = "") -> dict:
    sid = session_id
    if not sid:
        r = open_session(0, persist=False)  # user 0 = anonymous, nothing persisted
        if not r.get("ok"):
            return r
        sid = r["session_id"]
    nav = navigate(sid, url)
    nav["session_id"] = sid
    return nav


def get_content(session_id: str) -> dict:
    r = snapshot(session_id)
    if not r.get("ok"):
        return r
    return {"ok": True, "content": r["text"]}


def click(session_id: str, selector: str) -> dict:
    async def _go() -> dict:
        s = manager().get(session_id)
        await s.page.locator(selector).first.click(timeout=8000)
        return {"ok": True}
    return _call(_go(), 30)


def fill(session_id: str, selector: str, value: str) -> dict:
    async def _go() -> dict:
        s = manager().get(session_id)
        loc = s.page.locator(selector).first
        if (await loc.get_attribute("type") or "").lower() == "password":
            return {"ok": False, "error": "sensitive_field_use_vault_fill"}
        await loc.fill(value, timeout=8000)
        return {"ok": True}
    return _call(_go(), 30)


__all__ = [
    "BrowserError", "BrowserManager", "Session", "is_playwright_available", "manager",
    "open_session", "close_session", "navigate", "snapshot", "click_ref", "fill_ref",
    "press", "scroll", "screenshot", "vault_fill", "shutdown",
    "browse_url", "get_content", "click", "fill",
]
