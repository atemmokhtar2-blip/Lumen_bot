"""Server-side classifier for payment / irreversible browser actions.

Runs before any click or Enter (``Session.pre_activate``). The model's opinion
is never consulted. A match raises ``ApprovalRequired`` carrying a summary and
the visible amount (if any); the assistant runtime parks the task on HITL.
"""
from __future__ import annotations

import re
from typing import Any

_PAY = re.compile(
    r"(\bpay\b|pay now|place (your )?order|complete (your )?(order|purchase)|buy now|purchase|checkout|check out|"
    r"confirm (order|payment|purchase)|subscribe|start (free )?trial|donate|"
    r"ادفع|دفع|شراء|اشتري|إتمام الشراء|تأكيد الطلب|تأكيد الدفع|اشترك|تبرع|اطلب الآن)", re.I)
_IRREV = re.compile(
    r"(\bdelete\b|remove account|close account|deactivate|cancel (my )?(subscription|order|account)|"
    r"transfer|send money|withdraw|confirm transfer|permanently|unsubscribe all|"
    r"حذف|احذف|إلغاء الحساب|حذف نهائي|تحويل|سحب|إرسال الأموال)", re.I)
_AMOUNT = re.compile(
    r"((?:EGP|USD|EUR|GBP|SAR|AED|\$|€|£|ج\.م|جنيه)\s?\d[\d,]*(?:\.\d{1,2})?|\d[\d,]*(?:\.\d{1,2})?\s?(?:EGP|USD|EUR|GBP|SAR|AED|\$|€|£|ج\.م|جنيه))",
    re.I)


class ApprovalRequired(Exception):
    def __init__(self, kind: str, summary: dict[str, Any]) -> None:
        super().__init__(kind)
        self.kind = kind          # "pay" | "irreversible"
        self.summary = summary


def classify(element: dict, page_url: str = "", page_text: str = "") -> str:
    """Return "pay", "irreversible" or "" for the element about to be activated."""
    label = " ".join(str(element.get(k) or "") for k in ("name", "value", "href"))
    typ = element.get("type") or ""
    if _PAY.search(label) or (typ == "submit" and _PAY.search(page_url)):
        return "pay"
    if _IRREV.search(label):
        return "irreversible"
    # Enter on a checkout / payment page is as risky as clicking the button.
    if element.get("tag") == "key" and re.search(r"checkout|payment|pay|billing|order", page_url, re.I):
        return "pay"
    return ""


def visible_amount(page_text: str) -> str:
    """Largest-looking total near total/amount words, else the last amount on the page."""
    text = page_text or ""
    for m in re.finditer(r"((?<![a-z])total|amount due|grand total|الإجمالي|المجموع|الاجمالي)[^\n]{0,40}", text, re.I):
        a = _AMOUNT.search(m.group(0))
        if a:
            return a.group(1).strip()
    found = _AMOUNT.findall(text)
    return found[-1].strip() if found else ""


async def live_params(session: Any, element: dict, kind: str = "") -> dict[str, Any]:
    """Params bound into the HITL grant. Recomputed from the LIVE page at resume time,
    so a changed total / page / button label no longer matches the signed digest.
    Key names avoid key/token/secret/password (hitl.redact_secrets would mask them)."""
    from urllib.parse import urlsplit
    kind = kind or classify(element, session.page.url)
    try:
        text = await session.page.evaluate("document.body ? document.body.innerText.slice(0, 6000) : ''")
    except Exception:  # noqa: BLE001
        text = ""
    return {
        "kind": kind,
        "site": urlsplit(session.page.url).hostname or "",
        "action": (element.get("name") or "")[:80],
        "ref": element.get("ref") or "",
        "amount_shown": visible_amount(text) if kind == "pay" else "",
    }


async def pre_activate(session: Any, element: dict) -> None:
    kind = classify(element, session.page.url)
    if not kind:
        return
    p = await live_params(session, element, kind)
    raise ApprovalRequired(kind, {
        "site": p["site"], "action": p["action"], "ref": p["ref"], "amount": p["amount_shown"],
    })
