"""Assistant model calls: explicit provider order with immediate failover.

Order (env ``ASSISTANT_LLM_ORDER``, comma list of ``provider:model``):
    gemini:gemini-3.1-flash-lite, groq:openai/gpt-oss-120b
A rate limit / TPM / 429 / any provider error on one entry moves straight to the next
one (no sleeping, no retrying the same provider). Only when EVERY provider failed do
we back off briefly (``ASSISTANT_LLM_BACKOFF_SEC``, default 6, max 20) and go around
again, at most ``ASSISTANT_LLM_ROUNDS`` rounds (default 2). Then ``llm_exhausted``.
"""
from __future__ import annotations

import logging
import os
import time
from typing import Any

logger = logging.getLogger("lumen.assistant.llm")

DEFAULT_ORDER = "gemini:gemini-3.1-flash-lite,groq:openai/gpt-oss-120b"
_KEY_ENV = {"gemini": "GEMINI_API_KEY", "groq": "GROQ_API_KEY"}


def llm_order() -> list[tuple[str, str]]:
    raw = (os.getenv("ASSISTANT_LLM_ORDER") or DEFAULT_ORDER).strip()
    out: list[tuple[str, str]] = []
    for part in raw.split(","):
        prov, _, model = part.strip().partition(":")
        if prov.strip():
            out.append((prov.strip().lower(), model.strip()))
    return out


def describe_order() -> str:
    return " > ".join(f"{p}:{m}" for p, m in llm_order())


def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(os.getenv(name) or default)))
    except ValueError:
        return default


def _usable(provider: str) -> bool:
    try:
        if provider == "gemini":
            from lumen.engine.services.llm.key_pool import gemini_available
            return bool(gemini_available())
        if provider == "groq":
            from lumen.engine.services.llm.key_pool import groq_available
            return bool(groq_available())
    except Exception:  # noqa: BLE001
        return True
    return True


def decide_with_failover(messages: list[dict], user_id: int, *, schema_hint: str, tools: set[str]) -> dict[str, Any]:
    from lumen.engine.services.cline_runtime.agent_brain import decide, use_toolset
    from lumen.engine.services.cline_runtime.model_router import ModelChoice

    order = llm_order()
    rounds = _env_int("ASSISTANT_LLM_ROUNDS", 2, 1, 4)
    backoff = float(_env_int("ASSISTANT_LLM_BACKOFF_SEC", 6, 1, 20))
    calls = 0
    last: dict[str, Any] = {}
    for rnd in range(rounds):
        for provider, model in order:
            if not _usable(provider):
                logger.info("assistant llm: %s has no ready key, skipping", provider)
                continue
            choice = ModelChoice(provider, model, _KEY_ENV.get(provider, ""))
            calls += 1
            with use_toolset(tools, schema_hint, single=True):
                d = decide(messages, choice=choice, task="build", user_id=user_id,
                           history_keep=12, prompt_max_chars=14000)
            d["llm_calls"] = calls
            if d.get("error") and "insufficient" in str(d["error"]):
                return d
            if d.get("error"):
                logger.warning("assistant llm: %s:%s failed (%s) -> next provider",
                               provider, model, str(d["error"])[:140])
                last = d
                continue
            if not d.get("tool") and not d.get("finish"):
                logger.info("assistant llm: %s:%s gave no valid tool -> next provider", provider, model)
                last = d
                continue
            return d
        if rnd < rounds - 1:
            logger.warning("assistant llm: all providers failed, backing off %.0fs", backoff)
            time.sleep(backoff)
    return {"tool": None, "args": {}, "finish": False, "error": "llm_exhausted",
            "detail": str(last.get("error") or "")[:160], "llm_calls": calls}
