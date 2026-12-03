"""M1.3: assistant loop end-to-end with a scripted model and real Chromium."""
from __future__ import annotations

import json
import re

import pytest

from lumen.engine.services import browser_use
from lumen.engine.services.assistant_runtime import run_task
from lumen.engine.services.browser_use import guard
from lumen.platform import site_vault as sv
from tests.test_browser_core import _test_manager, https_server, needs_browser, profile_root  # noqa: F401

PW, USER = "Zx-secret-9981", "bob@example.com"


@pytest.fixture(autouse=True)
def _env(monkeypatch, profile_root):
    monkeypatch.setenv("ENVIRONMENT", "test")
    monkeypatch.setenv("TBE_TOKEN_SECRET", "unit-test-secret-" + "x" * 32)
    sv.set_backend(sv.MemoryBackend())
    yield
    browser_use.shutdown()
    sv.set_backend(None)


def _ref(messages, pattern):
    for m in reversed(messages):
        mm = re.search(pattern, m.get("content", ""))
        if mm:
            return mm.group(1)
    raise AssertionError(f"no match for {pattern}")


def _script(steps):
    it = iter(steps)
    seen = []

    def decide(messages, uid):
        seen.append(json.dumps(messages))
        return next(it)(messages)
    decide.seen = seen
    return decide


def _call(tool, **args):
    return lambda m: {"tool": tool, "args": args, "finish": tool == "finish", "parse_ok": True}


@needs_browser
def test_login_flow_model_never_sees_password(https_server, monkeypatch):
    url = https_server.replace("localhost", "127.0.0.1")
    monkeypatch.setattr(browser_use, "_mgr", _test_manager())
    sv.save_login(5, "127.0.0.1", USER, PW)
    sv.grant_site(5, "127.0.0.1")
    decide = _script([
        _call("browser_open", url=url), _call("browser_snapshot"),
        lambda m: {"tool": "vault_fill", "args": {
            "username_ref": _ref(m, r"\[(e\d+)\] input \"User"), "password_ref": _ref(m, r"\[(e\d+)\] input type=password")}},
        _call("browser_snapshot"),
        lambda m: {"tool": "browser_click", "args": {"ref": _ref(m, r"\[(e\d+)\] button[^\n]*\"Sign in\"")}},
        _call("browser_screenshot"),
        _call("finish", summary="signed in"),
    ])
    res = run_task("sign in", 5, decide_fn=decide)
    assert res.status == "done" and res.message == "signed in", res
    assert len(res.screenshots) == 1
    blob = "".join(decide.seen)
    assert PW not in blob and USER not in blob


@needs_browser
def test_pay_click_is_stopped_and_not_executed(https_server, monkeypatch):
    url = https_server.replace("localhost", "127.0.0.1")
    mgr = _test_manager()
    monkeypatch.setattr(browser_use, "_mgr", mgr)
    clicked = {"n": 0}

    def setup(m):  # turn the page into a checkout (simulates site content)
        s = next(iter(mgr._sessions.values()))
        browser_use.host.run(s.page.evaluate(
            "() => { document.body.innerHTML = '<h2>Total: EGP 250.00</h2>"
            "<button onclick=\"document.title=\\'PAID\\'\">Pay now</button>'; }"))
        return {"tool": "browser_snapshot", "args": {}}

    decide = _script([
        _call("browser_open", url=url), setup,
        lambda m: {"tool": "browser_click", "args": {"ref": _ref(m, r"\[(e\d+)\] button \"Pay now\"")}},
        _call("finish", summary="should never be reached"),
    ])
    res = run_task("buy it", 6, decide_fn=decide)
    assert res.status == "needs_approval", res
    assert res.approval["kind"] == "pay" and res.approval["amount"] == "EGP 250.00"
    s = next(iter(mgr._sessions.values()))  # session kept open for the approval flow
    assert browser_use.host.run(s.page.title()) != "PAID"


def test_guard_classifier():
    assert guard.classify({"name": "Place order", "tag": "button"}) == "pay"
    assert guard.classify({"name": "ادفع الآن", "tag": "button"}) == "pay"
    assert guard.classify({"name": "Delete account", "tag": "button"}) == "irreversible"
    assert guard.classify({"name": "Next", "tag": "button"}) == ""
    assert guard.classify({"tag": "key", "name": "Enter"}, "https://x.com/checkout/pay") == "pay"
    assert guard.visible_amount("Subtotal $5\nTotal: $12.50\nFooter") == "$12.50"


def test_budget_and_unknown_tool_are_safe(monkeypatch):
    class B:
        closed = []
        def open_session(self, uid): return {"ok": True, "session_id": "s"}
        def manager(self):
            class M:
                def get(self, sid):
                    return type("S", (), {})()
            return M()
        def close_session(self, sid, **k): self.closed.append(sid)
    b = B()
    res = run_task("x", 1, decide_fn=lambda m, u: {"tool": None, "args": {}}, browser=b, max_steps=3)
    assert res.status == "budget" and b.closed == ["s"]
    assert run_task("x", 0, decide_fn=None, browser=b).status == "failed"


def test_ask_user_on_login_wall_becomes_needs_login(monkeypatch):
    """Model asks the user to log in himself -> system converts it to the secure link flow."""
    from lumen.engine.services.assistant_runtime import runtime as rt

    class B:
        closed = False
        def open_session(self, uid): return {"ok": True, "session_id": "s"}
        def manager(self):
            class M:
                def get(s, sid):
                    class S: pre_activate = None; last_snapshot = {}
                    return S()
            return M()
        def snapshot(self, sid):
            return {"ok": True, "snapshot": {"url": "https://www.amazon.com/ap/signin", "elements": [
                {"ref": "e1", "tag": "input", "type": "email"}, {"ref": "e2", "tag": "input", "type": "password"}]}}
        def close_session(self, sid): self.closed = True
    monkeypatch.setattr("lumen.platform.site_vault.resolve_site_login", lambda *a, **k: None)
    seq = iter([{"tool": "ask_user", "args": {"question": "سجل دخول في المتصفح المفتوح"}}])
    r = rt.run_task("g", 1, decide_fn=lambda m, u: next(seq), browser=B())
    assert r.status == "needs_login" and r.message == "amazon.com"


# ---- login / verification walls (fake browser, no Chromium) ----
class _FB:
    def __init__(self, snap):
        self.snap, self.closed, self.dispatched = snap, False, []
    def open_session(self, uid): return {"ok": True, "session_id": "s"}
    def manager(self):
        fb = self
        class M:
            def get(s, sid):
                class S: pre_activate = None
                S.last_snapshot = fb.snap
                return S()
        return M()
    def snapshot(self, sid): return {"ok": True, "snapshot": self.snap}
    def screenshot(self, sid, *a, **k): return {"ok": True, "path": "/tmp/x.png"}
    def type(self, *a, **k): self.dispatched.append("type"); return {"ok": True}
    def fill_ref(self, *a, **k): self.dispatched.append("type"); return {"ok": True}
    def click(self, *a, **k): self.dispatched.append("click"); return {"ok": True}
    def close_session(self, sid): self.closed = True


def _run(snap, tool, monkeypatch, saved=False, args=None):
    from lumen.engine.services.assistant_runtime import runtime as rt
    monkeypatch.setattr("lumen.platform.site_vault.resolve_site_login", lambda *a, **k: ({"u": 1} if saved else None))
    monkeypatch.setattr("lumen.platform.site_vault.has_grant", lambda *a, **k: saved)
    b = _FB(snap)
    seq = iter([{"tool": tool, "args": args or {"ref": "e1", "text": "a@b.com"}}, {"tool": "finish", "args": {"summary": "ok"}, "finish": True}])
    r = rt.run_task("g", 1, decide_fn=lambda m, u: next(seq), browser=b)
    return r, b


_EMAIL_FIRST = {"url": "https://www.amazon.com/ap/signin", "title": "Sign in", "elements": [
    {"ref": "e1", "tag": "input", "type": "email", "nm": "email", "ac": "username"}]}


def test_email_first_login_wall_stops_before_typing(monkeypatch):
    r, b = _run(_EMAIL_FIRST, "browser_type", monkeypatch)
    assert r.status == "needs_login" and r.message == "amazon.com" and b.dispatched == [] and b.closed


def test_login_wall_also_before_click(monkeypatch):
    r, b = _run(_EMAIL_FIRST, "browser_click", monkeypatch, args={"ref": "e1"})
    assert r.status == "needs_login" and b.dispatched == []


def test_newsletter_box_on_normal_page_does_not_trip(monkeypatch):
    snap = {"url": "https://example.com/blog", "title": "Blog", "elements": [
        {"ref": "e1", "tag": "input", "type": "email", "nm": "email"}]}
    r, b = _run(snap, "browser_type", monkeypatch)
    assert r.status == "done"


def test_saved_login_and_grant_does_not_trip(monkeypatch):
    r, b = _run(_EMAIL_FIRST, "browser_type", monkeypatch, saved=True)
    assert r.status == "done"


@pytest.mark.parametrize("url,title,els", [
    ("https://www.amazon.com/checkpoint/continue", "Amazon", []),
    ("https://www.amazon.com/ap/cvf/request", "x", []),
    ("https://site.com/a", "Security challenge", []),
    ("https://site.com/a", "Hi", [{"ref": "e1", "tag": "input", "type": "text", "ac": "one-time-code"}]),
    ("https://site.com/a", "Hi", [{"ref": "e1", "tag": "input", "type": "text", "nm": "captcha_answer"}]),
])
def test_verification_wall(monkeypatch, url, title, els):
    r, b = _run({"url": url, "title": title, "elements": els}, "browser_snapshot", monkeypatch, args={})
    assert r.status == "needs_user_verification" and r.screenshots == ["/tmp/x.png"] and b.closed


def test_verification_message_arabic():
    import asyncio
    from lumen.bot.assistant_bridge import _render
    from lumen.engine.services.assistant_runtime.runtime import TaskResult
    t = asyncio.run(_render(TaskResult("needs_user_verification", "amazon.com"), 1))
    assert "تحقق إضافي" in t and "amazon.com" in t


def test_task_end_log_line(monkeypatch, caplog):
    import logging
    with caplog.at_level(logging.INFO):
        _run(_EMAIL_FIRST, "browser_type", monkeypatch)
    assert any(re.search(r"assistant task:\s*status=needs_login message=amazon.com steps=1 llm_calls=1 trace=-", m)
               for m in caplog.messages)
