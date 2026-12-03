"""run_task: goal -> loop(decide -> tool -> observation) -> TaskResult.

Synchronous (called through ``asyncio.to_thread`` by the bot). The LLM call is the
existing ``agent_brain.decide`` (same key pool, failover and credit charging) with
the assistant tool set scoped by ``use_toolset``.
"""
from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from .tools import ASSISTANT_TOOLS, SCHEMA_HINT, SYSTEM_PROMPT

logger = logging.getLogger("lumen.assistant")


@dataclass
class TaskResult:
    status: str                      # done | asked | needs_login | needs_user_verification | needs_approval | failed | budget | busy
    message: str = ""
    screenshots: list[str] = field(default_factory=list)
    approval: dict | None = None     # guard summary when status == needs_approval
    steps: int = 0
    session_id: str = ""
    trace: list[str] = field(default_factory=list)   # what was done, for the budget message


def _decide(messages: list[dict], user_id: int) -> dict:
    from .llm import decide_with_failover
    return decide_with_failover(messages, user_id, schema_hint=SCHEMA_HINT, tools=set(ASSISTANT_TOOLS))


def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(os.getenv(name) or default)))
    except ValueError:
        return default


def run_task(
    goal: str,
    user_id: int,
    *,
    decide_fn: Callable[[list[dict], int], dict] | None = None,
    browser: Any = None,
    on_progress: Callable[[str], None] | None = None,
    max_steps: int | None = None,
    time_budget: float | None = None,
) -> TaskResult:
    decide_fn = decide_fn or _decide
    if browser is None:
        from lumen.engine.services import browser_use as browser  # type: ignore[no-redef]
    max_steps = max_steps or _env_int("ASSISTANT_MAX_STEPS", 14, 3, 40)
    max_calls = _env_int("ASSISTANT_MAX_LLM_CALLS", 24, 4, 80)   # provider calls, incl. failovers
    llm_calls = 0
    trace: list[str] = []
    budget = time_budget or float(_env_int("ASSISTANT_TIME_BUDGET_SEC", 240, 30, 900))
    started = time.time()
    uid = int(user_id)
    if uid <= 0:
        return TaskResult("failed", "invalid_user")

    opened = browser.open_session(uid)
    if not opened.get("ok"):
        code = opened.get("error", "")
        return TaskResult("busy" if code == "browser_busy" else "failed", f"browser_unavailable:{code}")
    sid = opened["session_id"]
    result = TaskResult("failed", "no_result", session_id=sid)
    # Wire the payment / irreversible gate (server-side, model cannot skip it).
    try:
        from lumen.engine.services.browser_use import guard
        browser.manager().get(sid).pre_activate = guard.pre_activate
    except Exception:  # noqa: BLE001
        logger.warning("guard not installed; refusing to run without it")
        browser.close_session(sid)
        return TaskResult("failed", "guard_unavailable")

    messages: list[dict] = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": f"GOAL: {goal[:2000]}"},
    ]
    try:
        for step in range(1, max_steps + 1):
            if time.time() - started > budget:
                result = TaskResult("budget", "time_budget_exceeded", steps=step - 1, session_id=sid, trace=trace)
                break
            if llm_calls >= max_calls:
                result = TaskResult("budget", "llm_call_cap", steps=step - 1, session_id=sid,
                                    screenshots=result.screenshots, trace=trace)
                break
            d = decide_fn(messages, uid)
            llm_calls += int(d.get("llm_calls") or 1)
            if d.get("error") == "llm_exhausted":
                result = TaskResult("failed", "llm_exhausted", steps=step - 1, session_id=sid,
                                    screenshots=result.screenshots, trace=trace)
                break
            tool = d.get("tool")
            args = d.get("args") if isinstance(d.get("args"), dict) else {}
            result.steps = step
            if d.get("error") == "insufficient_credits" or (isinstance(d.get("error"), str) and "insufficient" in d["error"]):
                result = TaskResult("failed", "insufficient_credits", steps=step, session_id=sid)
                break
            if not tool:
                messages.append({"role": "user", "content": "Reply with exactly one valid tool JSON."})
                continue
            if tool == "finish" or d.get("finish"):
                result = TaskResult("done", str(args.get("summary") or d.get("summary") or "تم."), steps=step, session_id=sid,
                                    screenshots=result.screenshots)
                break
            if tool == "ask_user":
                kind, host = _page_wall(browser, sid, uid, fresh=True)
                if kind:  # never ask him to log in / verify himself: secure link or a plain explanation
                    result = _wall_result(browser, sid, kind, host, step, result)
                    break
                result = TaskResult("asked", str(args.get("question") or "")[:800], steps=step, session_id=sid,
                                    screenshots=result.screenshots)
                break
            if on_progress:
                try:
                    on_progress(f"{tool}")
                except Exception:  # noqa: BLE001
                    pass
            if tool in ("browser_type", "browser_click", "browser_press"):
                kind, host = _page_wall(browser, sid, uid)
                if kind:  # on a login/verification page we have no credential for: do not act
                    result.trace = trace
                    result = _wall_result(browser, sid, kind, host, step, result)
                    break
            trace.append(tool + (f" {str(args.get('url'))[:80]}" if tool == "browser_open" else ""))
            obs = _dispatch(browser, sid, uid, tool, args, result)
            if tool == "browser_snapshot" and not obs.get("login"):
                kind, host = _page_wall(browser, sid, uid)
                if kind == "verify":
                    result.trace = trace
                    result = _wall_result(browser, sid, kind, host, step, result)
                    break
                if kind == "login":
                    obs = {"login": host}
            if obs.get("login"):
                result = TaskResult("needs_login", str(obs["login"]), steps=step, session_id=sid,
                                    screenshots=result.screenshots)
                break
            if obs.get("approval"):
                result = TaskResult("needs_approval", "approval_required", approval=obs["approval"], steps=step,
                                    session_id=sid, screenshots=result.screenshots)
                break
            messages.append({"role": "assistant", "content": f"{tool} {args}"})
            messages.append({"role": "tool", "tool_name": tool, "content": obs.get("text", "")[:3000]})
        else:
            result = TaskResult("budget", "max_steps_reached", steps=max_steps, session_id=sid,
                                screenshots=result.screenshots, trace=trace)
    finally:
        keep_open = result.status == "needs_approval"
        if not keep_open:
            browser.close_session(sid)
        code = result.message if result.status in ("failed", "budget", "busy", "needs_login",
                                                   "needs_user_verification") else "-"
        logger.info("assistant task: status=%s message=%s steps=%s llm_calls=%s trace=%s",
                    result.status, str(code)[:60], result.steps, llm_calls,
                    ",".join(t.split()[0] for t in trace) or "-")
    return result


def _page_wall(browser: Any, sid: str, uid: int, *, fresh: bool = False) -> tuple[str, str]:
    """("login"|"verify"|"", host). Server-side so it does not depend on the model.

    login: login page (see snapshot.classify_page) AND no usable saved login+grant for the host.
    verify: checkpoint / captcha / OTP page; not supported, the task must stop.
    """
    try:
        if fresh:
            r = browser.snapshot(sid)
            snap = r.get("snapshot") if isinstance(r, dict) else {}
        else:
            snap = browser.manager().get(sid).last_snapshot or {}
        if not isinstance(snap, dict) or not snap:
            return "", ""
        from lumen.engine.services.browser_use.snapshot import classify_page
        from lumen.platform.site_vault import has_grant, normalize_host, resolve_site_login
        kind = classify_page(snap)
        url = str(snap.get("url") or "")
        host = normalize_host(url)
        if not kind or not host or not url.startswith("https://"):
            return "", ""
        if kind == "verify":
            return "verify", host
        if resolve_site_login(uid, url) is not None and has_grant(uid, host):
            return "", ""  # the model can vault_fill this one
        return "login", host
    except Exception:  # noqa: BLE001
        return "", ""


def _login_wall(browser: Any, sid: str, uid: int, *, fresh: bool = False) -> str:
    kind, host = _page_wall(browser, sid, uid, fresh=fresh)
    return host if kind == "login" else ""


def _wall_result(browser: Any, sid: str, kind: str, host: str, step: int, result: "TaskResult") -> "TaskResult":
    shots = list(result.screenshots)
    if kind == "verify":
        try:
            r = browser.screenshot(sid)
            if isinstance(r, dict) and r.get("ok") and r.get("path"):
                shots.append(r["path"])
        except Exception:  # noqa: BLE001
            pass
        return TaskResult("needs_user_verification", host, steps=step, session_id=sid, screenshots=shots,
                          trace=result.trace)
    return TaskResult("needs_login", host, steps=step, session_id=sid, screenshots=shots, trace=result.trace)


def _dispatch(browser: Any, sid: str, uid: int, tool: str, args: dict, result: TaskResult) -> dict:
    from lumen.engine.services.browser_use.guard import ApprovalRequired
    try:
        if tool == "browser_open":
            r = browser.navigate(sid, str(args.get("url") or ""))
            return {"text": _short(r)}
        if tool == "browser_snapshot":
            r = browser.snapshot(sid)
            return {"text": r.get("text") if r.get("ok") else _short(r)}
        if tool == "browser_click":
            r = browser.click_ref(sid, str(args.get("ref") or ""))
        elif tool == "browser_type":
            r = browser.fill_ref(sid, str(args.get("ref") or ""), str(args.get("text") or ""))
        elif tool == "browser_press":
            r = browser.press(sid, str(args.get("key") or ""))
        elif tool == "browser_scroll":
            r = browser.scroll(sid, int(args.get("dy") or 600))
        elif tool == "browser_screenshot":
            r = browser.screenshot(sid)
            if r.get("ok") and r.get("path"):
                result.screenshots.append(r["path"])
                r = {"ok": True, "note": "screenshot sent to the user"}
        elif tool == "vault_fill":
            r = browser.vault_fill(sid, uid, str(args.get("username_ref") or ""), str(args.get("password_ref") or ""))
        else:
            return {"text": f"unknown_tool:{tool}"}
        if isinstance(r, dict) and r.get("approval"):
            return {"approval": r["approval"]}
        if tool == "vault_fill" and isinstance(r, dict) and r.get("error") in ("no_saved_login", "grant_required"):
            return {"login": r.get("host") or "site"}
        return {"text": _short(r)}
    except ApprovalRequired as exc:  # pragma: no cover (sync path raises inside loop thread)
        return {"approval": {"kind": exc.kind, **exc.summary}}


def _short(r: Any) -> str:
    import json
    try:
        return json.dumps(r, ensure_ascii=False, default=str)[:1500]
    except Exception:  # noqa: BLE001
        return str(r)[:1500]
