"""Server-side classifier for payment / irreversible browser actions.

Runs before any click or Enter (``Session.pre_activate``). The model's opinion
is never consulted. A match raises ``ApprovalRequired`` carrying a summary and
the visible amount (if any); the assistant runtime parks the task on HITL.

Shops label the button that completes an order in many ways ("Pay now",
"Place order", "Finish", "Submit order", "Complete purchase", "Confirm"), so the
classifier matches a family of verbs instead of a fixed list:

* a strong pay/order verb parks on its own;
* a weaker verb (finish, submit, complete, place, confirm, order, send) parks when
  the label, the URL or the page text shows order context;
* navigation labels that merely mention order words (history, status, cancel,
  back) never park.

Over-parking costs the user one confirmation; under-parking spends their money,
so the bias is deliberately towards stopping.
"""
from __future__ import annotations

import re
from typing import Any

# Strong, unambiguous pay / order-completing labels: park wherever they appear.
_PAY_STRONG = re.compile(
    r"(\bpay\b|\bpay now\b|\bpurchase\b|\bbuy\b|\bbuy now\b|\bcheck ?out\b|\bsubscribe\b|\bdonate\b|"
    r"\bplace (?:your |the |an )?order\b|\bconfirm (?:your |the )?(?:order|payment|purchase)\b|"
    r"\bcomplete (?:your |the )?(?:order|purchase|payment)\b|"
    r"\bsubmit (?:your |the )?order\b|\bfinish (?:your |the )?order\b|\border now\b|"
    r"\bstart (?:my |your |the )?(?:free )?trial\b|\bupgrade\b|"
    r"ادفع|دفع|شراء|اشتري|إتمام الشراء|تأكيد الطلب|تأكيد الدفع|اشترك|تبرع|اطلب الآن)", re.I)

# Weaker verbs: only a payment when something around them says "order".
_PAY_WEAK = re.compile(
    r"(\bfinish\b|\bsubmit\b|\bcomplete\b|\bplace\b|\bconfirm\b|\border\b|\bsend\b|"
    r"إنهاء|إتمام|تأكيد|إرسال|اطلب|أرسل)", re.I)

# Order context: this page or label is somewhere a click can spend money.
_ORDER_CONTEXT = re.compile(
    r"(order|checkout|check out|payment|billing|purchase|cart|basket|subscription|invoice|"
    r"amount due|total|الطلب|الدفع|السلة|الفاتورة|الاشتراك|الإجمالي)", re.I)

# Labels that talk about orders but navigate instead of spending.
_PAY_NAV = re.compile(
    r"(history|status|track(?:ing)?|details|view order|my orders|orders|help|support|faq|"
    r"terms|policy|back|cancel|close|return|remove)", re.I)

_IRREV = re.compile(
    r"(\bdelete\b|remove account|close account|deactivate|cancel (my )?(subscription|order|account)|"
    r"transfer|send money|withdraw|confirm transfer|permanently|unsubscribe all|"
    r"حذف|احذف|إلغاء الحساب|حذف نهائي|تحويل|سحب|إرسال الأموال)", re.I)

_AMOUNT = re.compile(
    r"((?:EGP|USD|EUR|GBP|SAR|AED|\$|€|£|ج\.م|جنيه)\s?\d[\d,]*(?:\.\d{1,2})?|\d[\d,]*(?:\.\d{1,2})?\s?(?:EGP|USD|EUR|GBP|SAR|AED|\$|€|£|ج\.م|جنيه))",
    re.I)

# Total labels, strongest first: a grand total outranks a bare "total".
_TOTAL_LABELS = (
    re.compile(r"(grand total|order total|total due|amount due|total amount|balance due|"
               r"المجموع الكلي|الإجمالي المستحق|المبلغ المستحق|الإجمالي الكلي)", re.I),
    re.compile(r"(\btotal\b|الإجمالي|الاجمالي|المجموع)", re.I),
)
# "Total savings", "discount", "الإجمالي الفرعي" (subtotal) are not the total.
_SKIP_TOTAL = re.compile(r"(savings|discount|saved|you save|توفير|خصم|فرعي)", re.I)


class ApprovalRequired(Exception):
    def __init__(self, kind: str, summary: dict[str, Any]) -> None:
        super().__init__(kind)
        self.kind = kind          # "pay" | "irreversible"
        self.summary = summary


def classify(element: dict, page_url: str = "", page_text: str = "") -> str:
    """Return "pay", "irreversible" or "" for the element about to be activated."""
    label = " ".join(str(element.get(k) or "") for k in ("name", "value", "href"))
    typ = element.get("type") or ""
    if _PAY_STRONG.search(label):
        return "pay"
    if _IRREV.search(label):
        return "irreversible"
    if _PAY_NAV.search(label):
        return ""
    if _PAY_WEAK.search(label) and _ORDER_CONTEXT.search(" ".join((label, page_url or "", page_text or ""))):
        return "pay"
    # Enter on a checkout / payment page is as risky as clicking the button.
    if element.get("tag") == "key" and _PAY_STRONG.search(page_url or ""):
        return "pay"
    if typ == "submit" and _PAY_STRONG.search(page_url or ""):
        return "pay"
    return ""


def _amount_value(raw: str) -> float:
    try:
        return float(re.sub(r"[^\d.]", "", raw or "") or "-1")
    except ValueError:
        return -1.0


def visible_amount(page_text: str) -> str:
    """The number the approval message quotes: the grand total when the page shows one.

    Shops print "Item total", "Tax" and a final "Total"; quoting the first
    total-ish number understates what is about to be charged. The strongest
    total label wins, and within one label the largest amount printed next to
    it. Falls back to the last amount on the page.
    """
    text = page_text or ""
    lines = text.splitlines()
    best: tuple[int, float, str] | None = None       # (rank, value, raw)
    for i, line in enumerate(lines):
        for rank, pattern in enumerate(_TOTAL_LABELS):
            m = pattern.search(line)
            if not m:
                continue
            if _SKIP_TOTAL.search(line[m.end():m.end() + 24]):
                break                                    # "Total savings" is not the total
            amounts = _AMOUNT.findall(line)
            if not amounts:                              # value on the next line(s)
                for nxt in lines[i + 1:i + 3]:
                    amounts = _AMOUNT.findall(nxt)
                    if amounts:
                        break
            for raw in amounts:
                cand = (rank, _amount_value(raw), raw.strip())
                if best is None or cand[0] < best[0] or (cand[0] == best[0] and cand[1] > best[1]):
                    best = cand
            break
    if best is not None:
        return best[2]
    found = _AMOUNT.findall(text)
    return found[-1].strip() if found else ""


async def _page_text(session: Any) -> str:
    try:
        return await session.page.evaluate("document.body ? document.body.innerText.slice(0, 6000) : ''")
    except Exception:  # noqa: BLE001
        return ""


async def live_params(session: Any, element: dict, kind: str = "", text: str | None = None) -> dict[str, Any]:
    """Params bound into the HITL grant. Recomputed from the LIVE page at resume time,
    so a changed total / page / button label no longer matches the signed digest.
    Key names avoid key/token/secret/password (hitl.redact_secrets would mask them)."""
    from urllib.parse import urlsplit
    if text is None:
        text = await _page_text(session)
    kind = kind or classify(element, session.page.url, text)
    return {
        "kind": kind,
        "site": urlsplit(session.page.url).hostname or "",
        "action": (element.get("name") or "")[:80],
        "ref": element.get("ref") or "",
        "amount_shown": visible_amount(text) if kind == "pay" else "",
    }


async def pre_activate(session: Any, element: dict) -> None:
    text = await _page_text(session)
    kind = classify(element, session.page.url, text)
    if not kind:
        return
    p = await live_params(session, element, kind, text=text)
    raise ApprovalRequired(kind, {
        "site": p["site"], "action": p["action"], "ref": p["ref"], "amount": p["amount_shown"],
    })
