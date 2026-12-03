"""Per-user Playwright sessions behind the egress proxy.

One shared headless Chromium, one ``BrowserContext`` per (user, task) with:
  * the egress proxy as its only network path (see ``egress.py``),
  * sealed per-user storage state (``profiles.py``),
  * downloads, geolocation/camera/etc. permissions and service workers off,
  * a hard cap on concurrent contexts and an idle reaper.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit
from typing import Any, Callable, Awaitable

from . import profiles
from .egress import EgressProxy, check_url
from .snapshot import render_for_model, take_snapshot

logger = logging.getLogger("lumen.browser")


def _int_env(name: str, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(os.getenv(name) or default)))
    except ValueError:
        return default


_log = logging.getLogger("lumen.browser")
_LONG_SEG = re.compile(r"^[A-Za-z0-9_\-=.%~+]{20,}$")
_EMAIL = re.compile(r"\S+@\S+")


def safe_url(url: str) -> str:
    """host + path only (no query/fragment); long opaque path segments look like tokens."""
    try:
        u = urlsplit(url or "")
        segs = ["<redacted>" if _LONG_SEG.match(x) else x for x in (u.path or "").split("/")]
        return ((u.hostname or "") + "/".join(segs))[:120]
    except Exception:  # noqa: BLE001
        return "?"


def safe_text(text: str, n: int = 80) -> str:
    t = _EMAIL.sub("<email>", (text or "").replace("\n", " "))
    t = re.sub(r"[A-Za-z0-9_\-]{24,}", "<redacted>", t)
    return t[:n]


def _role(el: dict) -> str:
    return (el.get("role") or f"{el.get('tag', '?')}{'[' + el['type'] + ']' if el.get('type') else ''}")[:30]


class BrowserError(RuntimeError):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}:{detail}" if detail else code)
        self.code = code


@dataclass
class Session:
    session_id: str
    user_id: int
    context: Any
    page: Any
    created: float = field(default_factory=time.time)
    last_used: float = field(default_factory=time.time)
    last_snapshot: dict = field(default_factory=dict)
    # Hook run before click / press-Enter. May raise to veto (see guard.py).
    pre_activate: Callable[["Session", dict], Awaitable[None]] | None = None

    def touch(self) -> None:
        self.last_used = time.time()


class BrowserManager:
    def __init__(
        self,
        *,
        proxy: EgressProxy | None = None,
        url_check: Callable[[str], tuple[bool, str]] | None = None,
        ignore_https_errors: bool = False,  # tests only (self-signed local server)
    ) -> None:
        self._url_check = url_check or check_url
        self._ignore_https = ignore_https_errors
        self._pw: Any = None
        self._browser: Any = None
        self._proxy = proxy or EgressProxy()
        self._sessions: dict[str, Session] = {}
        self._lock = asyncio.Lock()
        self._reaper: asyncio.Task | None = None
        self.max_contexts = _int_env("BROWSER_MAX_CONTEXTS", 2, 1, 8)
        self.idle_sec = _int_env("BROWSER_SESSION_IDLE_SEC", 300, 30, 3600)
        self.nav_timeout_ms = _int_env("BROWSER_NAV_TIMEOUT_SEC", 25, 5, 90) * 1000
        self.sandbox_mode = "unknown"

    # -- lifecycle -----------------------------------------------------
    async def _ensure_browser(self) -> None:
        if self._browser is not None and self._browser.is_connected():
            return
        from playwright.async_api import async_playwright

        await self._proxy.start()
        if self._pw is None:
            self._pw = await async_playwright().start()
        base = ["--disable-dev-shm-usage", "--disable-gpu", "--disable-extensions",
                "--disable-background-networking", "--no-first-run",
                "--disable-features=Translate,MediaRouter"]
        want_sandbox = (os.getenv("BROWSER_CHROMIUM_SANDBOX") or "auto").strip().lower()
        last: Exception | None = None
        # Playwright passes --no-sandbox unless chromium_sandbox=True; prefer the
        # real sandbox and fall back only when the container forbids it.
        modes = {"auto": (True, False), "1": (True,), "true": (True,), "on": (True,)}.get(want_sandbox, (False,))
        for sandbox in modes:
            try:
                self._browser = await self._pw.chromium.launch(
                    chromium_sandbox=sandbox, args=base,
                    proxy={"server": "per-context"},
                )
                self.sandbox_mode = "sandboxed" if sandbox else "no-sandbox"
                if not sandbox:
                    logger.warning("chromium sandbox unavailable; running with --no-sandbox")
                break
            except Exception as exc:  # noqa: BLE001
                last = exc
        if self._browser is None:
            raise BrowserError("browser_launch_failed", type(last).__name__ if last else "")
        if self._reaper is None or self._reaper.done():
            self._reaper = asyncio.get_running_loop().create_task(self._reap_loop())

    async def _reap_loop(self) -> None:
        while True:
            await asyncio.sleep(30)
            try:
                await self.reap_idle()
            except Exception:  # noqa: BLE001
                logger.exception("reaper")

    async def reap_idle(self) -> int:
        now = time.time()
        stale = [s.session_id for s in self._sessions.values() if now - s.last_used > self.idle_sec]
        for sid in stale:
            await self.close_session(sid)
        return len(stale)

    async def shutdown(self) -> None:
        for sid in list(self._sessions):
            await self.close_session(sid)
        if self._reaper:
            self._reaper.cancel()
        if self._browser:
            await self._browser.close()
            self._browser = None
        if self._pw:
            await self._pw.stop()
            self._pw = None
        await self._proxy.stop()

    # -- sessions ------------------------------------------------------
    def get(self, session_id: str) -> Session:
        s = self._sessions.get(session_id)
        if s is None:
            raise BrowserError("no_such_session")
        s.touch()
        return s

    def sessions_for(self, user_id: int) -> list[Session]:
        return [s for s in self._sessions.values() if s.user_id == user_id]

    async def open_session(self, user_id: int, *, persist: bool = True) -> Session:
        async with self._lock:
            await self._ensure_browser()
            # Single-flight per user: a new task replaces that user's old session.
            for old in self.sessions_for(user_id):
                await self._close(old, save=persist)
            if len(self._sessions) >= self.max_contexts:
                raise BrowserError("browser_busy", f"max_contexts={self.max_contexts}")
            state = profiles.load_state(user_id) if persist and user_id else None
            ctx = await self._browser.new_context(
                proxy={"server": self._proxy.server_url,
                       "username": self._proxy.username, "password": self._proxy.password},
                storage_state=state,
                accept_downloads=False,
                ignore_https_errors=self._ignore_https,
                service_workers="block",
                viewport={"width": 1100, "height": 800},
                locale="en-US",
                permissions=[],
                java_script_enabled=True,
            )
            ctx.set_default_timeout(self.nav_timeout_ms)
            await ctx.route("**/*", self._route_guard)
            page = await ctx.new_page()
            sess = Session(secrets.token_urlsafe(9), user_id, ctx, page)
            ctx.on("page", lambda p, s=sess: self._adopt_popup(s, p))
            self._sessions[sess.session_id] = sess
            return sess

    def _adopt_popup(self, sess: Session, page: Any) -> None:
        sess.page = page

    async def _route_guard(self, route: Any) -> None:
        url = route.request.url
        if url.startswith(("data:", "blob:", "about:")):
            await route.continue_()
            return
        ok, reason = self._url_check(url)
        if not ok:
            logger.warning("route blocked %s (%s)", url[:100], reason)
            await route.abort("blockedbyclient")
            return
        await route.continue_()

    async def _close(self, sess: Session, *, save: bool) -> None:
        self._sessions.pop(sess.session_id, None)
        if save and sess.user_id:
            try:
                profiles.save_state(sess.user_id, await sess.context.storage_state())
            except Exception:  # noqa: BLE001
                logger.warning("state save failed for user=%s", sess.user_id)
        try:
            await sess.context.close()
        except Exception:  # noqa: BLE001
            pass

    async def close_session(self, session_id: str, *, save: bool = True) -> None:
        s = self._sessions.get(session_id)
        if s is not None:
            await self._close(s, save=save)

    # -- actions -------------------------------------------------------
    async def navigate(self, session_id: str, url: str) -> dict:
        s = self.get(session_id)
        ok, reason = self._url_check(url)
        if not ok:
            return {"ok": False, "error": f"egress_blocked:{reason}"}
        try:
            resp = await s.page.goto(url, wait_until="domcontentloaded", timeout=self.nav_timeout_ms)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"navigation_failed:{str(exc).splitlines()[0][:160]}"}
        title = await s.page.title()
        _log.info("browser navigate: %s status=%s", safe_url(s.page.url), resp.status if resp else None)
        return {"ok": True, "status": resp.status if resp else None, "url": s.page.url,
                "title": title}

    async def snapshot(self, session_id: str) -> dict:
        s = self.get(session_id)
        try:
            await s.page.wait_for_load_state("domcontentloaded", timeout=5000)
        except Exception:  # noqa: BLE001
            pass
        snap = await take_snapshot(s.page)
        s.last_snapshot = snap
        _log.info("browser snapshot: host=%s title=%r elements=%d", (urlsplit(s.page.url).hostname or ""),
                  safe_text(snap.get("title", "")), len(snap.get("elements") or []))
        return snap

    async def snapshot_text(self, session_id: str) -> str:
        return render_for_model(await self.snapshot(session_id))

    def _locator(self, s: Session, ref: str) -> Any:
        ref = (ref or "").strip()
        if not ref.startswith("e") or not ref[1:].isdigit():
            raise BrowserError("bad_ref", ref[:20])
        return s.page.locator(f'[data-lref="{ref}"]').first

    def _element(self, s: Session, ref: str) -> dict:
        for e in (s.last_snapshot or {}).get("elements") or []:
            if e.get("ref") == ref:
                return e
        raise BrowserError("stale_ref", ref)

    async def live_params(self, session_id: str, ref: str) -> dict:
        from . import guard
        s = self.get(session_id)
        return await guard.live_params(s, self._element(s, ref))

    async def click_ref(self, session_id: str, ref: str, *, approved: bool = False) -> dict:
        """``approved=True`` skips the guard; only the HITL-confirmed path may pass it."""
        s = self.get(session_id)
        el = self._element(s, ref)
        if s.pre_activate is not None and not approved:
            await s.pre_activate(s, el)  # may raise to park for approval
        _log.info("browser click: role=%s ref=%s host=%s", _role(el), ref, urlsplit(s.page.url).hostname or "")
        await self._locator(s, ref).click(timeout=8000)
        try:
            await s.page.wait_for_load_state("domcontentloaded", timeout=4000)
        except Exception:  # noqa: BLE001
            pass
        return {"ok": True, "url": s.page.url}

    async def fill_ref(self, session_id: str, ref: str, text: str) -> dict:
        s = self.get(session_id)
        el = self._element(s, ref)
        if el.get("sensitive"):
            return {"ok": False, "error": "sensitive_field_use_vault_fill"}
        if len(text) > 2000:
            return {"ok": False, "error": "text_too_long"}
        _log.info("browser type: role=%s ref=%s host=%s", _role(el), ref, urlsplit(s.page.url).hostname or "")
        await self._locator(s, ref).fill(text, timeout=8000)
        return {"ok": True}

    async def press(self, session_id: str, key: str) -> dict:
        s = self.get(session_id)
        if key.lower() in {"enter", "return"} and s.pre_activate is not None:
            await s.pre_activate(s, {"ref": "", "tag": "key", "name": "Enter"})
        await s.page.keyboard.press(key[:30])
        return {"ok": True}

    async def scroll(self, session_id: str, dy: int = 600) -> dict:
        s = self.get(session_id)
        await s.page.mouse.wheel(0, max(-3000, min(3000, int(dy))))
        return {"ok": True}

    async def screenshot(self, session_id: str, path: str | None = None, *, full_page: bool = False) -> dict:
        s = self.get(session_id)
        out = Path(path) if path else Path(profiles.user_dir(s.user_id)) / f"shot-{int(time.time())}.png"
        out.parent.mkdir(parents=True, exist_ok=True)
        await s.page.screenshot(path=str(out), full_page=full_page, type="png")
        _log.info("browser screenshot: saved %s host=%s", out.name, urlsplit(s.page.url).hostname or "")
        return {"ok": True, "path": str(out)}
