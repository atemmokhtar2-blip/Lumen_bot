# Assistant layer M1: status (branch assistant/m1-browser-core)

Done and tested (tests/test_browser_core.py, tests/test_site_vault.py, 51 tests):
- M1.1 `lumen/engine/services/browser_use/`: egress proxy (HTTPS CONNECT only, :443, public IPs only, pinned resolution),
  sealed per-user storage state, sessions with context cap, DOM snapshot with refs and password masking.
- M1.2 `lumen/platform/site_vault/` + alembic 20260903_0004 + `browser_use/vault_fill.py`.

Not done yet: M1.3 assistant loop (needs ContextVar tool set in agent_brain, assistant_runtime, router capability,
Telegram vault collection + screenshot send), M1.4 pay gate (guard.py + HITL, amount in raw params, avoid keys containing
key/token/secret/password), M1.5 Dockerfile + ASSISTANT_ENABLED flag.

Baseline (untouched Lumen branch) test failures are recorded per file; only compare against those.
Existing browser block in cline_runtime/agent_fs is intentionally left in place (coding loop); the assistant uses its own dispatcher.

## M1.3 wiring plan (verified against current code)
- `agent_brain.use_toolset` done (commit "scoped tool set"): ContextVar-scoped allowed tools + schema hint, decision cache off.
- Hook 1 (credential collection): top of `lumen/bot/routers/message_router.py::_handle_message_body`, BEFORE the early
  conversation-history record (otherwise a typed password lands in history). If `context.user_data["assistant_login"]`
  is set, consume the message (username -> password steps), seal via `site_vault.save_login`, delete the user's message.
- Hook 2 (tasks): right after `try_handle_hitl_message` (so تأكيد/رفض still work). Triggers: `/do <task>`, `نفذ: <task>`;
  gated by ASSISTANT_ENABLED and ASSISTANT_USER_IDS (default ALLOWED_USER_IDS). Normal chat/generation untouched.
- Runtime: `lumen/engine/services/assistant_runtime/` runs sync in a worker thread via `asyncio.to_thread`.
- Env: ALLOWED_USER_IDS / LOCK_BOT_TO_ALLOWLIST gate the bot; `config.py` is closed-by-default.
