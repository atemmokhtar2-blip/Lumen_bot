"""Browser-side credential fill. The model passes refs only; it never gets a value.

Safety rules enforced here (not by the model):
* the login is looked up for the host of the page the browser is *actually on*,
  never for a host the model names (a phishing page cannot receive creds saved
  for another site);
* the site must have a grant (first use on a site needs user approval);
* the password ref must be a real ``type=password`` input and the username ref a
  non-password text-like input;
* the tool result contains only ``{"ok", "filled", "host"}``.
"""
from __future__ import annotations

import asyncio
from typing import Any


async def vault_fill(mgr: Any, session_id: str, user_id: int,
                     username_ref: str = "", password_ref: str = "") -> dict:
    import logging
    r = await _vault_fill(mgr, session_id, user_id, username_ref, password_ref)
    logging.getLogger("lumen.browser").info(
        "browser vault_fill: result=%s host=%s", "ok" if r.get("ok") else r.get("error", "error"), r.get("host", "-"))
    return r


async def _vault_fill(mgr: Any, session_id: str, user_id: int,
                      username_ref: str = "", password_ref: str = "") -> dict:
    from lumen.platform.site_vault import has_grant, normalize_host, resolve_site_login

    s = mgr.get(session_id)
    if int(user_id) != int(s.user_id) or int(user_id) <= 0:
        return {"ok": False, "error": "session_user_mismatch"}
    page_url = s.page.url
    host = normalize_host(page_url)
    if not page_url.startswith("https://") or not host:
        return {"ok": False, "error": "page_not_https"}
    if not (username_ref or password_ref):
        return {"ok": False, "error": "no_refs"}
    login = await asyncio.to_thread(resolve_site_login, user_id, page_url)
    if login is None:
        return {"ok": False, "error": "no_saved_login", "host": host}
    if not await asyncio.to_thread(has_grant, user_id, host):
        del login
        return {"ok": False, "error": "grant_required", "host": host}
    filled: list[str] = []
    try:
        for ref, kind in ((username_ref, "username"), (password_ref, "password")):
            if not ref:
                continue
            el = mgr._element(s, ref)
            if el.get("tag") != "input" and el.get("tag") != "textarea":
                return {"ok": False, "error": f"{kind}_ref_not_input"}
            is_pw = el.get("type") == "password"
            if kind == "password" and not is_pw:
                return {"ok": False, "error": "password_ref_not_password_field"}
            if kind == "username" and is_pw:
                return {"ok": False, "error": "username_ref_is_password_field"}
            value = login.password if kind == "password" else login.username
            loc = mgr._locator(s, ref)
            await loc.fill(value, timeout=8000)
            await loc.evaluate("e => e.setAttribute('data-lvault', '1')")  # value hidden from snapshots
            filled.append(kind)
    finally:
        del login
    return {"ok": True, "filled": filled, "host": host}
