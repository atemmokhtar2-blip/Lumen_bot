"""Telegram glue for the assistant: /do, "نفذ:", /forget. Off unless ASSISTANT_ENABLED=1."""
from __future__ import annotations

import asyncio
import logging
import os
import re

logger = logging.getLogger("lumen.assistant.bot")

_TRIGGER = re.compile(r"^\s*(?:/do(?:@\w+)?(?=\s|$)|نفذ(?=[\s:：]|$))\s*[:：]?\s*(.*)$", re.S | re.I)


def enabled() -> bool:
    return (os.getenv("ASSISTANT_ENABLED") or "0").strip().lower() in {"1", "true", "yes", "on"}


def user_allowed(uid: int) -> bool:
    raw = os.getenv("ASSISTANT_USER_IDS")
    if raw is not None and raw.strip():
        ids = {int(x) for x in raw.replace(" ", "").split(",") if x.strip().lstrip("-").isdigit()}
    else:
        from lumen.bot.config import ALLOWED_USER_IDS
        ids = set(ALLOWED_USER_IDS)
    return uid in ids


def parse_trigger(text: str) -> str | None:
    m = _TRIGGER.match(text or "")
    if not m:
        return None
    return m.group(1).strip()


async def _reply(message, text: str) -> None:
    try:
        await message.reply_text(text[:3900])
    except Exception:  # noqa: BLE001
        logger.exception("assistant reply failed")


async def handle_task(update, context, task: str) -> bool:
    """Returns True if the message was consumed."""
    message = update.effective_message
    user = update.effective_user
    if not enabled() or not user or not user_allowed(int(user.id)):
        return False
    if not task:
        await _reply(message, "اكتب المهمة بعد الأمر، مثال:\n/do افتح example.com وقولي العنوان")
        return True
    await _reply(message, "تمام، شغال على المهمة… (ممكن تاخد لحد 4 دقايق)")
    uid = int(user.id)
    try:
        from lumen.engine.services.assistant_runtime import run_task
        res = await asyncio.to_thread(run_task, task, uid)
    except Exception:  # noqa: BLE001
        logger.exception("assistant run_task crashed")
        await _reply(message, "حصلت مشكلة داخلية في المساعد. جرب تاني.")
        return True
    for path in res.screenshots[-3:]:
        try:
            with open(path, "rb") as fh:
                await message.reply_photo(fh)
        except Exception:  # noqa: BLE001
            logger.warning("screenshot send failed")
    await _reply(message, await _render(res, uid))
    return True


async def _render(res, uid: int) -> str:
    s = res.status
    if s == "done":
        return res.message or "تم."
    if s == "asked":
        return f"محتاج منك: {res.message}"
    if s == "needs_login":
        return await asyncio.to_thread(_login_link_text, uid, res.message)
    if s == "needs_approval":
        a = res.approval or {}
        return (
            "وقفت قبل خطوة حساسة (دفع/إجراء مش بيتراجع عنه) وما نفذتهاش.\n"
            f"التفاصيل: {a}\nالموافقة على الدفع لسه مش مفعلة في النسخة دي."
        )
    if s == "busy":
        return "المتصفح مشغول دلوقتي، جرب بعد شوية."
    if s == "budget":
        return "المهمة خدت وقت أو خطوات أكتر من الحد المسموح، وقفتها."
    return f"ماقدرتش أكمل ({res.message})."


def _login_link_text(uid: int, host: str) -> str:
    try:
        from lumen.platform.site_vault import links
        token = links.create_link(uid, host)
        url = links.build_url(token)
    except Exception as exc:  # noqa: BLE001
        logger.warning("link creation failed: %s", type(exc).__name__)
        return f"محتاج حسابك على {host} بس مقدرتش أعمل لينك الدخول (PUBLIC_BASE_URL مش مضبوط)."
    return (
        f"محتاج تسجيل دخول على {host}.\nافتح اللينك ده واكتب اليوزر والباسورد هناك (مرة واحدة، صالح 15 دقيقة):\n{url}\n"
        "لا تكتب الباسورد هنا في الشات. بعد ما تحفظه ابعتلي المهمة تاني."
    )


async def cmd_do(update, context) -> None:
    text = update.effective_message.text or ""
    await handle_task(update, context, parse_trigger(text) or "")


async def cmd_forget(update, context) -> None:
    message = update.effective_message
    user = update.effective_user
    if not enabled() or not user or not user_allowed(int(user.id)):
        return
    site = " ".join(context.args or []).strip()
    if not site:
        await _reply(message, "اكتب: /forget example.com")
        return
    from lumen.platform.site_vault import forget_site
    ok = await asyncio.to_thread(forget_site, int(user.id), site)
    await _reply(message, "اتمسح." if ok else "مفيش حاجة محفوظة للموقع ده.")
