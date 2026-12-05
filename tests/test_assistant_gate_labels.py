"""Pay-gate regressions: the order-completing label family and the quoted amount.

Every label that can complete an order must park the task on HITL, and the
approval must quote the grand total rather than the first total-ish number on
the page. Both were wrong before this file existed: "Finish" (saucedemo's own
final button) sailed through, and a page showing "Item total / Tax / Total"
quoted the item subtotal.
"""
from __future__ import annotations

import json
import re

import pytest

from lumen.engine.services import browser_use
from lumen.engine.services.assistant_runtime import run_task
from lumen.engine.services.browser_use import guard
from lumen.platform import site_vault as sv
from tests.test_browser_core import _test_manager, https_server, needs_browser, profile_root  # noqa: F401

SHOP_URL = "https://shop.example.com/cart"

# Every phrasing a shop can put on the button that completes an order.
PAY_LABELS = [
    "Pay", "Pay now", "Pay £10", "Place order", "Place your order", "Place an order",
    "Complete purchase", "Complete your order", "Complete payment",
    "Confirm order", "Confirm payment", "Confirm purchase",
    "Submit order", "Submit your order", "Finish", "Finish order", "Finish and pay",
    "Buy now", "Buy", "Checkout", "Check out", "Order now", "Order",
    "Subscribe", "Start free trial", "Start my free trial", "Upgrade",
    "ادفع", "ادفع الآن", "تأكيد الطلب", "إتمام الشراء", "اشتري", "اشترك", "اطلب الآن",
]

# Labels that mention order words but only navigate.
SAFE_LABELS = [
    "Continue", "Save and continue", "Add to cart", "Next", "Back", "Remove",
    "View order history", "Order status", "Track order", "Order details",
    "Search", "Apply coupon", "Cancel", "Close",
]


@pytest.fixture(autouse=True)
def _env(monkeypatch, profile_root):
    monkeypatch.setenv("ENVIRONMENT", "test")
    monkeypatch.setenv("TBE_TOKEN_SECRET", "unit-test-secret-" + "x" * 32)
    sv.set_backend(sv.MemoryBackend())
    yield
    browser_use.shutdown()
    sv.set_backend(None)


@pytest.mark.parametrize("label", PAY_LABELS)
def test_order_completing_label_parks(label):
    assert guard.classify({"name": label, "tag": "button"}, SHOP_URL) == "pay"


@pytest.mark.parametrize("label", SAFE_LABELS)
def test_navigation_label_does_not_park(label):
    assert guard.classify({"name": label, "tag": "button"}, SHOP_URL) == ""


def test_weak_verb_needs_order_context():
    # "Finish" outside any order context is a wizard step, not a payment.
    assert guard.classify({"name": "Finish", "tag": "button"}, "https://quiz.example.com/step/3") == ""
    # ...but the same label on a cart page or a page showing a total is a payment.
    assert guard.classify({"name": "Finish", "tag": "button"}, "https://shop.example.com/cart") == "pay"
    assert guard.classify({"name": "Finish", "tag": "button"}, "https://quiz.example.com/step/3",
                          "Your score\nTotal: 8/10") == "pay"


def test_irreversible_and_enter_unchanged():
    assert guard.classify({"name": "Delete account", "tag": "button"}) == "irreversible"
    assert guard.classify({"name": "Cancel order", "tag": "button"}, SHOP_URL) == "irreversible"
    assert guard.classify({"tag": "key", "name": "Enter"}, "https://x.com/checkout/pay") == "pay"
    assert guard.classify({"tag": "key", "name": "Enter"}, "https://x.com/search") == ""


AMOUNTS = [
    ("Item total: $29.99\nTax: $2.40\nTotal: $32.39", "$32.39"),
    ("Subtotal $5\nTotal: $12.50\nFooter", "$12.50"),
    ("Order summary\nSubtotal\t$5.00\nShipping\t$3.00\nGrand total\t$8.00", "$8.00"),
    ("Total\n$32.39", "$32.39"),
    ("Total savings: $5.00\nTotal: $32.39", "$32.39"),
    ("Item total: $29.99", "$29.99"),
    ("الإجمالي الفرعي: 100 ج.م\nالضريبة: 14 ج.م\nالإجمالي: 114 ج.م", "114 ج.م"),
    ("Subtotal: EGP 250.00\nAmount due: EGP 287.50", "EGP 287.50"),
]


@pytest.mark.parametrize("text,expected", AMOUNTS)
def test_visible_amount_prefers_the_grand_total(text, expected):
    assert guard.visible_amount(text) == expected


# ---------------------------------------------------------------- end to end
def _ref(messages, pattern):
    for m in reversed(messages):
        mm = re.search(pattern, m.get("content", ""))
        if mm:
            return mm.group(1)
    raise AssertionError(f"no match for {pattern}")


def _script(steps):
    it = iter(steps)
    return lambda messages, uid: next(it)(messages)


def _call(tool, **args):
    return lambda m: {"tool": tool, "args": args, "finish": tool == "finish", "parse_ok": True}


@needs_browser
def test_finish_click_parks_and_never_executes(https_server, monkeypatch):
    """The exact gap: a "Finish" button on a page showing subtotal, tax and total."""
    url = https_server.replace("localhost", "127.0.0.1")
    mgr = _test_manager()
    monkeypatch.setattr(browser_use, "_mgr", mgr)

    def setup(m):  # simulate a checkout summary page
        s = next(iter(mgr._sessions.values()))
        browser_use.host.run(s.page.evaluate(
            "() => { document.body.innerHTML = '<h2>Order summary</h2>"
            "<p>Item total: $29.99</p><p>Tax: $2.40</p><p>Total: $32.39</p>"
            "<button onclick=\"document.title=42\">Finish</button>'; }"))
        return {"tool": "browser_snapshot", "args": {}}

    decide = _script([
        _call("browser_open", url=url), setup,
        lambda m: {"tool": "browser_click", "args": {"ref": _ref(m, r"\[(e\d+)\] button \"Finish\"")}},
        _call("finish", summary="should never be reached"),
    ])
    res = run_task("finish the order", 7, decide_fn=decide)
    assert res.status == "needs_approval", res
    assert res.approval["kind"] == "pay"
    assert res.approval["action"] == "Finish"
    assert res.approval["amount"] == "$32.39", json.dumps(res.approval)
    s = next(iter(mgr._sessions.values()))          # parked, session kept open
    assert browser_use.host.run(s.page.title()) != "42"
