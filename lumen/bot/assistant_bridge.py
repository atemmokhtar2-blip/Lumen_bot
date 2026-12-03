"""Telegram glue for the assistant: /do, "نفذ:", /forget. Off unless ASSISTANT_ENABLED=1."""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time

logger = logging.getLogger("lumen.assistant.bot")

_SEP = r"[/\\:：]"
# Forms accepted after normalisation (Arabic keyboards often move the slash to the end):
#   /do task   /do@bot task   do/ task   do: task   do :task   /نفذ task   نفذ task   نفذ: task   نفذ/ task
# Bare English "do task" is NOT accepted (it is an ordinary sentence start).
_TRIGGER = re.compile(
    r"^\s*(?:"
    r"/\s*do(?:@\w+)?(?!\w)\s*" + _SEP + r"?"
    r"|do\s*" + _SEP +
    r"|/?\s*نفذ(?!\w)\s*" + _SEP + r"?"
    r")\s*(.*)$",
    re.S | re.I,
)
_TASHKEEL = re.compile("[\u064b-\u065f\u0670\u0640]")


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


_INVISIBLE = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069\ufeff\u061c"), None)


def normalize(text: str) -> str:
    t = (text or "").translate(_INVISIBLE).replace("\uff0f", "/").replace("\u2044", "/")
    return _TASHKEEL.sub("", t)


def parse_trigger(text: str) -> str | None:
    t = normalize(text)
    m = _TRIGGER.match(t)
    if not m:
        return None
    logger.info("assistant: trigger matched on %r", t[:60])
    return m.group(1).strip()


_SEND_ATTEMPTS = 3
_SEND_BACKOFF = (1.0, 2.0)


async def _send_with_retry(label: str, size: int, send) -> bool:
    """Run ``send()`` (a fresh Telegram request each time) up to 3 times: 1s, 2s backoff.
    Never raises; a send failure must not abort the task or lose the text silently."""
    for attempt in range(1, _SEND_ATTEMPTS + 1):
        try:
            await send()
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("assistant %s: send attempt %d/%d failed (%s)", label, attempt, _SEND_ATTEMPTS,
                           type(exc).__name__)
            if attempt < _SEND_ATTEMPTS:
                await asyncio.sleep(_SEND_BACKOFF[attempt - 1])
    logger.error("assistant %s: send failed after %d attempts len=%d", label, _SEND_ATTEMPTS, size)
    return False


async def _reply(message, text: str, *, status: str = "info") -> bool:
    text = text[:3900]
    logger.info("assistant reply: sending len=%d status=%s", len(text), status)
    return await _send_with_retry("reply", len(text), lambda: message.reply_text(text))


async def _send_photo(message, path: str) -> bool:
    async def _once():
        with open(path, "rb") as fh:   # fresh file handle per attempt
            await message.reply_photo(fh)
    return await _send_with_retry("photo", 0, _once)


async def handle_task(update, context, task: str) -> bool:
    """Returns True if the message was consumed."""
    message = update.effective_message
    user = update.effective_user
    if not enabled() or not user:
        return False
    if not user_allowed(int(user.id)):
        logger.info("assistant: user %s not allowed (set ASSISTANT_USER_IDS)", int(user.id))
        await _reply(message, "المساعد غير مفعّل لحسابك.")
        return True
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
    if res.status == "needs_login":
        _RESUME[uid] = {"goal": task, "at": time.time()}
    for path in res.screenshots[-3:]:
        await _send_photo(message, path)
    status = {"done": "ok", "failed": "error", "budget": "error", "busy": "error"}.get(res.status, res.status)
    await _reply(message, await _render(res, uid), status=status)
    return True


async def _render(res, uid: int) -> str:
    s = res.status
    if s == "done":
        return res.message or "تم."
    if s == "asked":
        return f"محتاج منك: {res.message}"
    if s == "needs_login":
        return await asyncio.to_thread(_login_link_text, uid, res.message)
    if s == "needs_user_verification":
        return (f"موقع {res.message} بيطلب تحقق إضافي (رمز 2FA أو كابتشا أو فحص أمان)، وده لسه مش مدعوم في المساعد، "
                "فوقفت المهمة بدل ما أكمل غلط. مرفق لقطة من الصفحة.")
    if s == "needs_approval":
        return await asyncio.to_thread(_park_for_approval, uid, res)
    if s == "busy":
        return "المتصفح مشغول دلوقتي، جرب بعد شوية."
    if s == "budget":
        why = {"llm_call_cap": "وصلت للحد الأقصى لاستدعاءات الذكاء الاصطناعي للمهمة الواحدة",
               "time_budget_exceeded": "المهمة خدت وقت أطول من المسموح",
               }.get(res.message, f"وصلت للحد الأقصى للخطوات ({res.steps})")
        done = "، ".join(res.trace[-6:]) or "لسه ما بدأتش خطوات فعلية"
        return (f"وقفت لأن {why}.\nاللي عملته: {done}.\n"
                "الباقي: أكمل من اللي وصلت له بإرسال المهمة تاني بتفاصيل أدق أو مقسمة لخطوات أصغر.")
    if s == "failed" and res.message == "llm_exhausted":
        return ("مزودات الذكاء الاصطناعي كلها مضغوطة دلوقتي (حد الاستخدام). "
                + (f"اللي عملته: {'، '.join(res.trace[-6:])}. " if res.trace else "")
                + "جرب تاني بعد دقيقة.")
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
        f"محتاج تسجيل دخول على موقع {host}.\n"
        f"افتح الرابط ده، واكتب اليوزر والباسورد هناك (الرابط يشتغل مرة واحدة وينتهي بعد 15 دقيقة):\n{url}\n"
        "الباسورد بيتحفظ مشفر ومش بيظهر لي ولا في الشات. وبعد ما تخلص ابعت لي «تم» وأكمل المهمة."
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


# ---------------------------------------------------------------- M1.4: pay / irreversible gate
_PENDING: dict[int, dict] = {}


def _tool_for(kind: str) -> str:
    return "browser_pay" if kind == "pay" else "browser_irreversible"


def _park_for_approval(uid: int, res) -> str:
    """Bind the parked click to HITL. The signed params include the amount on screen."""
    from lumen.engine.services import browser_use as bu
    from lumen.engine.services.multi_agent import get_blackboard
    from lumen.engine.services.multi_agent.hitl import confirmation_token_for_state, request_confirmation
    from lumen.engine.services.multi_agent.state import AgentState

    a = res.approval or {}
    live = bu.live_params(res.session_id, a.get("ref", ""))
    if not live.get("site"):
        bu.close_session(res.session_id)
        return "وقفت قبل خطوة حساسة وما قدرتش أجهز طلب الموافقة، فلغيت المهمة."
    tool = _tool_for(live["kind"])
    state = AgentState(user_id=uid, principal_id=f"telegram:{uid}", user_text="assistant_browser_action")
    pending = request_confirmation(
        state, tool, raw_params=live,
        reason=f"{live['site']}: {live['action']} {live['amount_shown']}".strip(),
        board=get_blackboard(),
    )
    _PENDING[uid] = {
        "state_id": state.state_id, "action_id": pending.action_id,
        "token": confirmation_token_for_state(state),
        "session_id": res.session_id, "ref": live["ref"], "tool": tool,
    }
    amount = f"\nالمبلغ الظاهر في الصفحة: {live['amount_shown']}" if live["amount_shown"] else "\n(مفيش مبلغ ظاهر في الصفحة)"
    return (
        "⚠️ وقفت قبل خطوة حساسة، ما اتنفذش حاجة.\n"
        f"الموقع: {live['site']}\nالزر: {live['action']}{amount}\n"
        "ابعت «تأكيد» للتنفيذ أو «رفض» للإلغاء. لو المبلغ أو الصفحة اتغيروا قبل ما تأكد، هتتطلب موافقة جديدة."
    )


def has_pending(uid: int) -> bool:
    return uid in _PENDING


async def handle_confirmation(update, context, text: str) -> bool:
    """Runs BEFORE the generic HITL bridge so a browser action is never confirmed by it."""
    user = update.effective_user
    message = update.effective_message
    if not enabled() or not user or int(user.id) not in _PENDING:
        return False
    from lumen.engine.services.multi_agent.hitl import parse_confirmation_message
    parsed = parse_confirmation_message(text or "")
    if parsed is None:
        return False
    uid = int(user.id)
    p = _PENDING.pop(uid)
    verb = parsed[0]
    out = await asyncio.to_thread(_resolve, uid, p, verb)
    await _reply(message, out[0])
    for path in out[1]:
        await _send_photo(message, path)
    return True


def _resolve(uid: int, p: dict, verb: str) -> tuple[str, list[str]]:
    from lumen.engine.services import browser_use as bu
    from lumen.engine.services.multi_agent import get_blackboard
    from lumen.engine.services.multi_agent.hitl import confirm_action, consume_execute_grant, reject_action
    principal = f"telegram:{uid}"
    sid = p["session_id"]
    if verb == "reject":
        reject_action(p["state_id"], p["action_id"], user_id=uid, principal_id=principal)
        bu.close_session(sid)
        return "تمام، ألغيت. ما اتنفذش حاجة.", []
    ok, state, reason = confirm_action(
        p["state_id"], p["action_id"], user_id=uid, principal_id=principal, confirm_token=p["token"])
    if not ok or state is None:
        bu.close_session(sid)
        return f"الموافقة ما اتقبلتش ({reason}). ما اتنفذش حاجة.", []
    live = bu.live_params(sid, p["ref"])
    if not live.get("site"):
        bu.close_session(sid)
        return "الجلسة انتهت قبل التنفيذ. ما اتنفذش حاجة، ابعت المهمة من جديد.", []
    # Grant is bound to the full params digest, including the amount that was on screen.
    if not consume_execute_grant(state, p["tool"], user_id=uid, principal_id=principal, params=live):
        bu.close_session(sid)
        return "الصفحة أو المبلغ اتغيروا من وقت طلب الموافقة، فما نفذتش. ابعت المهمة من جديد وهتتطلب موافقة جديدة.", []
    r = bu.click_approved(sid, p["ref"])
    shot = bu.screenshot(sid)
    bu.close_session(sid)
    paths = [shot["path"]] if shot.get("ok") and shot.get("path") else []
    if not r.get("ok"):
        return f"حاولت أنفذ بس فشلت ({r.get('error')}).", paths
    return "اتنفذت الضغطة المعتمدة. راجع الصورة. لو فيه خطوات تانية ابعت مهمة جديدة.", paths


# ---------------------------------------------------------------- resume after the login link
_RESUME: dict[int, dict] = {}
_RESUME_TTL = 30 * 60
_DONE_WORDS = {"تم", "تمت", "خلصت", "خلص", "done", "تم الحفظ", "حفظت"}


async def handle_resume(update, context, text: str) -> bool:
    """User replied "تم" after saving the login: re-run the task he asked for."""
    user = update.effective_user
    if not enabled() or not user:
        return False
    uid = int(user.id)
    pend = _RESUME.get(uid)
    if not pend:
        return False
    if (text or "").translate(_INVISIBLE).strip().strip("!.،") .lower() not in _DONE_WORDS:
        return False
    _RESUME.pop(uid, None)
    if time.time() - pend["at"] > _RESUME_TTL:
        await _reply(update.effective_message, "المهمة القديمة انتهت، ابعتها من جديد.")
        return True
    logger.info("assistant: resuming task for uid=%s after login", uid)
    return await handle_task(update, context, pend["goal"])
