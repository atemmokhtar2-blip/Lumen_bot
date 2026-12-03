import asyncio
import pytest
from lumen.bot import assistant_bridge as ab
from lumen.engine.services import browser_use as bu
from lumen.engine.services.assistant_runtime.runtime import TaskResult
from lumen.engine.services.multi_agent import blackboard as bb


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("ASSISTANT_ENABLED", "1")
    monkeypatch.setenv("ASSISTANT_USER_IDS", "9")
    ab._PENDING.clear()
    bb.set_blackboard(bb.MemoryBlackboard())
    state = {"amount": "$50.00", "clicks": [], "closed": []}
    monkeypatch.setattr(bu, "live_params", lambda sid, ref: {
        "kind": "pay", "site": "shop.example.com", "action": "Pay now", "ref": ref,
        "amount_shown": state["amount"]})
    monkeypatch.setattr(bu, "click_approved", lambda sid, ref: state["clicks"].append(ref) or {"ok": True})
    monkeypatch.setattr(bu, "screenshot", lambda sid, **k: {"ok": False})
    monkeypatch.setattr(bu, "close_session", lambda sid, **k: state["closed"].append(sid) or {"ok": True})
    return state


class Msg:
    def __init__(self): self.out = []
    async def reply_text(self, t): self.out.append(t)
    async def reply_photo(self, f): pass


class Upd:
    def __init__(self):
        self.effective_message = Msg()
        class U: id = 9
        self.effective_user = U()


def park():
    res = TaskResult("needs_approval", "approval_required", session_id="S1",
                     approval={"kind": "pay", "site": "shop.example.com", "action": "Pay now", "ref": "e7", "amount": "$50.00"})
    return ab._park_for_approval(9, res)


def test_confirm_clicks_once_with_same_amount(env):
    txt = park()
    assert "$50.00" in txt and 9 in ab._PENDING
    u = Upd()
    assert asyncio.run(ab.handle_confirmation(u, None, "تأكيد")) is True
    assert env["clicks"] == ["e7"]
    assert 9 not in ab._PENDING
    # replay does nothing
    assert asyncio.run(ab.handle_confirmation(Upd(), None, "تأكيد")) is False
    assert env["clicks"] == ["e7"]


def test_changed_amount_refuses(env):
    park()
    env["amount"] = "$500.00"
    u = Upd()
    asyncio.run(ab.handle_confirmation(u, None, "تأكيد"))
    assert env["clicks"] == []
    assert "اتغيروا" in u.effective_message.out[0]


def test_reject_never_clicks(env):
    park()
    u = Upd()
    asyncio.run(ab.handle_confirmation(u, None, "رفض"))
    assert env["clicks"] == [] and "S1" in env["closed"]


def test_unrelated_text_keeps_pending(env):
    park()
    assert asyncio.run(ab.handle_confirmation(Upd(), None, "مرحبا")) is False
    assert 9 in ab._PENDING


def test_risk_registered():
    from lumen.engine.services.tool_runtime.registry import tool_requires_confirmation, tool_risk_level
    assert tool_risk_level("browser_pay") == "critical" and tool_requires_confirmation("browser_irreversible")
