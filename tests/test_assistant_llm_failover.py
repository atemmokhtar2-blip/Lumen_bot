import pytest
from lumen.engine.services.assistant_runtime import llm, runtime as rt
from lumen.engine.services.cline_runtime import agent_brain as ab


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.delenv("ASSISTANT_LLM_ORDER", raising=False)
    monkeypatch.setattr(llm, "_usable", lambda p: True)
    monkeypatch.setattr(llm.time, "sleep", lambda s: (_ for _ in ()).throw(AssertionError("must not sleep here")))


def test_default_order_gemini_first():
    assert llm.llm_order()[0] == ("gemini", "gemini-3.1-flash-lite")
    assert llm.llm_order()[1] == ("groq", "openai/gpt-oss-120b")
    assert llm.describe_order().startswith("gemini:gemini-3.1-flash-lite > groq:")


def test_rate_limit_fails_over_immediately(monkeypatch):
    seen = []
    def fake(messages, *, choice, **k):
        seen.append(choice.provider)
        if choice.provider == "gemini":
            return {"tool": None, "error": "gemini_http_429:quota"}
        return {"tool": "browser_snapshot", "args": {}}
    monkeypatch.setattr(ab, "decide", fake)
    d = llm.decide_with_failover([], 1, schema_hint="h", tools={"finish"})
    assert d["tool"] == "browser_snapshot" and seen == ["gemini", "groq"] and d["llm_calls"] == 2


def test_all_exhausted_backs_off_once_then_reports(monkeypatch):
    slept = []
    monkeypatch.setattr(llm.time, "sleep", lambda s: slept.append(s))
    monkeypatch.setattr(ab, "decide", lambda m, *, choice, **k: {"tool": None, "error": "429"})
    d = llm.decide_with_failover([], 1, schema_hint="h", tools={"finish"})
    assert d["error"] == "llm_exhausted" and len(slept) == 1 and d["llm_calls"] == 4


def test_runtime_reports_llm_exhausted_and_call_cap():
    class B:
        def open_session(self, uid): return {"ok": True, "session_id": "s"}
        def manager(self):
            class M:
                def get(s, sid):
                    class S: pre_activate = None; last_snapshot = {}
                    return S()
            return M()
        def snapshot(self, sid): return {"ok": True, "snapshot": {"url": "https://a.com", "elements": []}, "text": "x"}
        def close_session(self, sid): pass
    r = rt.run_task("g", 1, decide_fn=lambda m, u: {"error": "llm_exhausted"}, browser=B())
    assert r.status == "failed" and r.message == "llm_exhausted"
    r = rt.run_task("g", 1, decide_fn=lambda m, u: {"tool": "browser_snapshot", "args": {}, "llm_calls": 10}, browser=B())
    assert r.status == "budget" and r.message == "llm_call_cap" and r.trace


def test_groq_tpm_in_single_mode_raises_instead_of_sleeping(monkeypatch):
    from lumen.engine.services.llm import key_pool
    ready = [[("k1", "x")]]
    monkeypatch.setattr(key_pool, "groq_available", lambda: ready.pop() if ready else [])
    monkeypatch.setattr(key_pool, "mark_cooldown", lambda *a, **k: None)
    monkeypatch.setattr(key_pool, "pool_status", lambda: {"groq_keys_ready": 0})
    class R:
        status_code = 429
        text = "Rate limit TPM. Please try again in 12s"
    monkeypatch.setattr(ab.requests, "post", lambda *a, **k: R())
    monkeypatch.setattr(ab.time, "sleep", lambda s: (_ for _ in ()).throw(AssertionError("slept")))
    with ab.use_toolset({"finish"}, "h", single=True):
        with pytest.raises(RuntimeError, match="groq_rate_limited_tpm"):
            ab._call_groq("s", "u", "openai/gpt-oss-120b")
