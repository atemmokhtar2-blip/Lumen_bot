"""Site-login link page: GET shows a form for one host, POST seals it into the vault.

Capability URL: the unguessable single-use token IS the authorisation (bound to
user + host server-side). Nothing from the form chooses the user or the host.
"""
from __future__ import annotations

import html
import logging
import os

from aiohttp import web

logger = logging.getLogger("lumen_api.site_login")

_HEADERS = {
    "Cache-Control": "no-store", "Pragma": "no-cache", "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
}
_MAX_BODY = 4096

_PAGE = """<!doctype html><html lang="ar" dir="rtl"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex">
<title>Lumen</title><style>body{{font-family:system-ui;max-width:420px;margin:12vh auto;padding:0 18px}}
input,button{{width:100%;padding:12px;margin:8px 0;font-size:16px;box-sizing:border-box}}
button{{background:#2563eb;color:#fff;border:0;border-radius:8px}}p{{color:#444}}</style>
{body}</html>"""


def _page(body: str, status: int = 200) -> web.Response:
    return web.Response(text=_PAGE.format(body=body), status=status, content_type="text/html", headers=_HEADERS)


def _gone() -> web.Response:
    return _page("<h3>الرابط غير صالح أو انتهت صلاحيته</h3><p>اطلب رابطًا جديدًا من البوت.</p>", 404)


def _log_rejected(token: str, method: str) -> None:
    # Tokens are single use and hashed at rest, so "expired" and "already used" look the same.
    logger.info("site_login: token rejected (expired or already used) method=%s token_prefix=%s",
                method, (token or "")[:6])


async def show_form(request: web.Request) -> web.Response:
    from lumen.platform.site_vault.links import peek_link
    rec = peek_link(request.match_info.get("token", ""))
    if rec is None:
        _log_rejected(request.match_info.get("token", ""), "get")
        return _gone()
    return _page(
        f"<h3>حفظ حساب موقع <bdi dir='ltr'>{html.escape(rec.host)}</bdi></h3>"
        "<p>يُحفظ مشفرًا ولا يظهر للنموذج أبدًا، ولا يُرسل في المحادثة.</p>"
        "<form method='post' autocomplete='off'>"
        "<input name='username' placeholder='اسم المستخدم / الإيميل' required maxlength='320' autocomplete='off'>"
        "<input name='password' type='password' placeholder='كلمة المرور' required maxlength='1024' autocomplete='off'>"
        "<button type='submit'>حفظ</button></form>")


async def submit_form(request: web.Request) -> web.Response:
    from lumen.platform.site_vault import grant_site, save_login
    from lumen.platform.site_vault.links import consume_link, peek_link
    token = request.match_info.get("token", "")
    if request.content_length is not None and request.content_length > _MAX_BODY:
        return _page("<h3>الطلب كبير</h3>", 413)
    if peek_link(token) is None:
        _log_rejected(token, "post")
        return _gone()
    data = await request.post()
    username = str(data.get("username") or "").strip()
    password = str(data.get("password") or "")
    if not username or not password or len(username) > 320 or len(password) > 1024:
        return _page("<h3>البيانات ناقصة</h3><p>ارجع واملأ الخانتين.</p>", 400)
    rec = consume_link(token)  # atomic single use; a second POST gets None
    if rec is None:
        _log_rejected(token, "post")
        return _gone()
    try:
        save_login(rec.user_id, rec.host, username, password)
        grant_site(rec.user_id, rec.host)  # submitting this form is the user's consent for this host
    except Exception:  # noqa: BLE001
        logger.exception("site_login save failed user=%s host=%s", rec.user_id, rec.host)
        return _page("<h3>تعذر الحفظ</h3><p>اطلب رابطًا جديدًا من البوت.</p>", 500)
    logger.info("site_login: form submitted user=%s host=%s consumed=true", rec.user_id, rec.host)
    _notify(rec.user_id, f"✅ تم حفظ حسابك لموقع {rec.host} مشفرًا. ارجع للمحادثة وكمّل طلبك.")
    return _page("<h3>✅ تم الحفظ</h3><p>ارجع إلى تيليجرام.</p>")


def _notify(user_id: int, text: str) -> None:
    """Best effort Telegram confirmation. Never includes credential values."""
    tok = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
    if not tok:
        return
    try:
        import requests
        requests.post(f"https://api.telegram.org/bot{tok}/sendMessage",
                      json={"chat_id": int(user_id), "text": text}, timeout=5)
    except Exception:  # noqa: BLE001
        logger.debug("notify failed", exc_info=True)
