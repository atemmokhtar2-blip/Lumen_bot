import asyncio
import pytest
from lumen.bot import assistant_bridge as ab
from lumen.engine.services.assistant_runtime import runtime as rt
from lumen.platform.site_vault import links


def test_parse_trigger():
    assert ab.parse_trigger("/do افتح موقع") == "افتح موقع"
    assert ab.parse_trigger("نفذ: افتح x.com") == "افتح x.com"
    assert ab.parse_trigger("/do@MyBot hi") == "hi"
    assert ab.parse_trigger("hello نفذ") is None
    assert ab.parse_trigger("/dont") is None


def test_disabled_and_allowlist(monkeypatch):
    monkeypatch.delenv("ASSISTANT_ENABLED", raising=False)
    assert not ab.enabled()
    monkeypatch.setenv("ASSISTANT_ENABLED", "1")
    monkeypatch.setenv("ASSISTANT_USER_IDS", "5, 7")
    assert ab.enabled() and ab.user_allowed(7) and not ab.user_allowed(8)


class _Msg:
    def __init__(self): self.out = []; self.photos = 0
    async def reply_text(self, t): self.out.append(t)
    async def reply_photo(self, f): self.photos += 1


class _U:
    def __init__(self, uid, text=""):
        self.effective_message = _Msg(); self.effective_message.text = text
        class X: id = uid
        self.effective_user = X()


def test_disabled_not_consumed(monkeypatch):
    monkeypatch.delenv("ASSISTANT_ENABLED", raising=False)
    u = _U(1)
    assert asyncio.run(ab.handle_task(u, None, "x")) is False


def test_needs_login_sends_link(monkeypatch):
    monkeypatch.setenv("ASSISTANT_ENABLED", "1")
    monkeypatch.setenv("ASSISTANT_USER_IDS", "1")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://example.test")
    links.set_store(links.MemoryLinks())
    monkeypatch.setattr("lumen.engine.services.assistant_runtime.run_task",
                        lambda goal, uid, **k: rt.TaskResult("needs_login", "shop.example.com"))
    u = _U(1)
    assert asyncio.run(ab.handle_task(u, None, "اشتري")) is True
    txt = u.effective_message.out[-1]
    assert "https://example.test/v1/site-login/" in txt and "shop.example.com" in txt


def test_runtime_needs_login_on_missing_credentials():
    class B:
        def open_session(self, uid): return {"ok": True, "session_id": "s"}
        def manager(self):
            class M:
                def get(s, sid):
                    class S: pre_activate = None
                    return S()
            return M()
        def vault_fill(self, sid, uid, a, b): return {"ok": False, "error": "no_saved_login", "host": "a.com"}
        def close_session(self, sid): self.closed = True
    seq = iter([{"tool": "vault_fill", "args": {"username_ref": "e1", "password_ref": "e2"}}])
    r = rt.run_task("g", 1, decide_fn=lambda m, u: next(seq), browser=B())
    assert r.status == "needs_login" and r.message == "a.com"


def test_login_server_routes():
    from lumen.api.login_server import create_login_app
    paths = {r.resource.canonical for r in create_login_app().router.routes() if r.resource}
    assert "/v1/site-login/{token}" in paths and "/health" in paths
    assert not any("generate" in p or "billing" in p for p in paths)


def test_parse_trigger_with_rtl_marks_and_fullwidth_slash():
    assert ab.parse_trigger("\u200f/do افتح موقع امازون") == "افتح موقع امازون"
    assert ab.parse_trigger("\u202bنفذ: افتح x") == "افتح x"
    assert ab.parse_trigger("\uff0fdo hi") == "hi"


def test_not_allowed_gets_reply_not_fallthrough(monkeypatch):
    monkeypatch.setenv("ASSISTANT_ENABLED", "1")
    monkeypatch.setenv("ASSISTANT_USER_IDS", "5")
    u = _U(1)
    assert asyncio.run(ab.handle_task(u, None, "x")) is True
    assert "غير مفعّل" in u.effective_message.out[-1]


@pytest.mark.parametrize("text,task", [
    ("do/ افتح موقع امازون بحسابي", "افتح موقع امازون بحسابي"),
    ("/do افتح x", "افتح x"),
    ("do : افتح x", "افتح x"),
    ("do: افتح x", "افتح x"),
    ("/ do افتح x", "افتح x"),
    ("\u200fdo/ افتح x", "افتح x"),
    ("  \u202b/do\u202c  افتح x", "افتح x"),
    ("نفذ افتح x", "افتح x"),
    ("نفّذ افتح x", "افتح x"),
    ("نفذ: افتح x", "افتح x"),
    ("نفذ/ افتح x", "افتح x"),
    ("/نفذ افتح x", "افتح x"),
    ("DO/ open x", "open x"),
])
def test_forgiving_trigger(text, task):
    assert ab.parse_trigger(text) == task


@pytest.mark.parametrize("text", ["do you know the time", "نفذت المهمة", "hello do/ x", "/dont x", "done: x", "ندفذ x"])
def test_trigger_non_matches(text):
    assert ab.parse_trigger(text) is None


def test_login_message_has_link_expiry_and_resume(monkeypatch):
    monkeypatch.setenv("ASSISTANT_ENABLED", "1")
    monkeypatch.setenv("ASSISTANT_USER_IDS", "1")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://example.test")
    links.set_store(links.MemoryLinks())
    ab._RESUME.clear()
    calls = []
    def fake(goal, uid, **k):
        calls.append(goal)
        return rt.TaskResult("needs_login", "www.amazon.com") if len(calls) == 1 else rt.TaskResult("done", "خلصت")
    monkeypatch.setattr("lumen.engine.services.assistant_runtime.run_task", fake)
    u = _U(1)
    asyncio.run(ab.handle_task(u, None, "هات طلباتي"))
    txt = u.effective_message.out[-1]
    assert "https://example.test/v1/site-login/" in txt and "15 دقيقة" in txt and "تم" in txt
    assert "نافذة" not in txt and "المتصفح المفتوح" not in txt
    # unrelated text does not resume; "تم" does and re-runs the same goal
    assert asyncio.run(ab.handle_resume(_U(1), None, "اهلا")) is False
    u2 = _U(1)
    assert asyncio.run(ab.handle_resume(u2, None, "تم")) is True
    assert calls == ["هات طلباتي", "هات طلباتي"] and u2.effective_message.out[-1] == "خلصت"


def test_reply_retries_then_succeeds_and_logs(monkeypatch, caplog):
    import logging
    caplog.set_level(logging.INFO)
    slept = []
    async def fake_sleep(s): slept.append(s)
    monkeypatch.setattr(ab.asyncio, "sleep", fake_sleep)
    class Flaky:
        n = 0
        async def reply_text(self, t):
            Flaky.n += 1
            if Flaky.n < 3:
                raise ConnectionError("tls handshake")
    assert asyncio.run(ab._reply(Flaky(), "نتيجة سرية", status="ok")) is True
    assert Flaky.n == 3 and slept == [1.0, 2.0]
    # the platform SecretRedactFilter rewrites ": " to ":" in log lines; compare modulo that
    log = "\n".join(r.getMessage() for r in caplog.records).replace(": ", ":")
    assert "assistant reply:sending len=10 status=ok" in log and "نتيجة" not in log


def test_reply_total_failure_does_not_raise_and_logs(monkeypatch, caplog):
    import logging
    caplog.set_level(logging.INFO)
    async def fake_sleep(s): pass
    monkeypatch.setattr(ab.asyncio, "sleep", fake_sleep)
    class Dead:
        async def reply_text(self, t): raise ConnectionError("x")
    assert asyncio.run(ab._reply(Dead(), "abc", status="error")) is False
    assert "assistant reply:send failed after 3 attempts len=3" in "\n".join(r.getMessage() for r in caplog.records).replace(": ", ":")


def test_browser_log_helpers_redact():
    from lumen.engine.services.browser_use.sessions import safe_url, safe_text
    assert safe_url("https://a.com/reset/ABCDEFGHIJKLMNOPQRSTUVWX123?token=abc#x") == "a.com/reset/<redacted>"
    assert safe_url("https://www.amazon.com/gp/css/order-history?ref=1") == "www.amazon.com/gp/css/order-history"
    assert "<email>" in safe_text("Sign in me@x.com") and "me@x.com" not in safe_text("Sign in me@x.com")
