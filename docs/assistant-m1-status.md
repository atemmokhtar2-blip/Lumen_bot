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

## Update: M1.3 runtime done; login collection is a LINK lane (user decision, overrides ForceReply)
Done: assistant_runtime (run_task loop, scripted-model e2e tests incl. pay click stopped before execution, login without
password reaching the model), browser_use/guard.py classifier (ApprovalRequired parks the task; HITL binding is M1.4).
Link lane plan: `site_vault/links.py` (token = 32B urlsafe, only sha256 stored, bound to (user_id, host), TTL 15 min,
single-use consumed atomically at POST via Redis SET NX / in-memory in dev), aiohttp routes GET/POST
`/v1/site-login/{token}` in lumen/api/routes (form shows the host only, no JS libs, CSP default-src 'none'; form-action 'self',
Cache-Control no-store), POST seals via `save_login` + `grant_site` (submitting the form is the user's explicit consent for
that host), the bot then confirms without echoing values. Needs PUBLIC_BASE_URL (runtime_config) on the Railway service.
Remaining: links + routes + tests, bot hooks (/do, نفذ:, screenshot send, link request on no_saved_login), HITL binding of
the pay gate (amount in raw params), Dockerfile + ASSISTANT_ENABLED, full per-file regression comparison, PR (target Lumen, no merge).
