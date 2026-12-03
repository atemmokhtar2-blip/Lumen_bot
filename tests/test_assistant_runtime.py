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
